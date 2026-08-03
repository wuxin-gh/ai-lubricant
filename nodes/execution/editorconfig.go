package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	agentcomposev2 "model-api/nodes/common/proto/agentcompose/v2"
)

// This file writes each editor's on-disk configuration so the provider CLI on
// this node talks DIRECTLY to the caller's LLM service (no server-side proxy)
// and loads the requested MCP servers. The node is self-contained: it does not
// import pkg/llms (which pulls in daemon-only, non-cross-compilable deps); the
// config formats here mirror what the daemon writes for its local sessions.
//
// Config lives under the session home dir (<workDir>/.agent-compose/home), which
// the runtime is told to use as the editor's HOME via --home. Skills and plugins
// sync into their own per-session dirs.

const (
	// codexManagedMCPStart/End bracket the block this node owns in config.toml so
	// a rewrite replaces exactly the managed servers and leaves anything else the
	// user placed in the file intact.
	codexManagedMCPStart = "# agent-compose managed mcp start"
	codexManagedMCPEnd   = "# agent-compose managed mcp end"

	// llmKeyEnvVar is the env var codex's config.toml references for the API key,
	// so the key stays out of the on-disk config file.
	llmKeyEnvVar = "AGENT_COMPOSE_LLM_KEY"
)

// writeLLMConfig points the session's editor at the LLM service in llm, writing
// whatever on-disk config that provider needs. For env-only providers (claude,
// gemini) the LLM config is delivered through the process environment (see
// llmEnv) and this only needs to handle providers that read a config file.
func (m *sessionManager) writeLLMConfig(session *nodeSession, llm *agentcomposev2.NodeLLMConfig) error {
	if llm == nil {
		return nil
	}
	switch normalizeProvider(session.provider) {
	case "codex":
		return writeCodexRuntimeConfig(session.home, llm)
	case "opencode":
		return writeOpenCodeRuntimeConfig(session.home, llm)
	default:
		// claude/gemini: env-based, handled by llmEnv at process start.
		return nil
	}
}

// writeMCPConfig rewrites the session editor's MCP configuration to exactly the
// given set (empty clears the managed block).
func (m *sessionManager) writeMCPConfig(session *nodeSession, mcps []*agentcomposev2.MCPServerSpec) error {
	switch normalizeProvider(session.provider) {
	case "codex":
		return writeCodexMCPConfig(session.home, mcps)
	case "opencode":
		return writeOpenCodeMCPConfig(session.home, mcps)
	case "claude":
		return writeClaudeMCPConfig(session.home, mcps)
	default:
		return nil
	}
}

// normalizeProvider maps provider aliases to a canonical name.
func normalizeProvider(provider string) string {
	switch strings.ToLower(strings.TrimSpace(provider)) {
	case "claude", "claude-code", "claude_code":
		return "claude"
	case "codex":
		return "codex"
	case "gemini", "gemini-cli", "gemini_cli":
		return "gemini"
	case "opencode", "open-code", "open_code":
		return "opencode"
	default:
		return strings.ToLower(strings.TrimSpace(provider))
	}
}

// ── codex (TOML) ────────────────────────────────────────────────────────────

func codexConfigPath(home string) string {
	return filepath.Join(home, ".codex", "config.toml")
}

func writeCodexRuntimeConfig(home string, llm *agentcomposev2.NodeLLMConfig) error {
	baseURL := strings.TrimRight(strings.TrimSpace(llm.GetEndpoint()), "/")
	model := strings.TrimSpace(llm.GetModel())
	if baseURL == "" {
		return nil
	}
	path := codexConfigPath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("create codex config dir: %w", err)
	}
	wireAPI := normalizeWireAPI(llm.GetProtocol())
	// Preserve any managed MCP block already on disk when rewriting the head.
	existing, _ := os.ReadFile(path)
	managed := extractManagedTextBlock(string(existing), codexManagedMCPStart, codexManagedMCPEnd)
	head := fmt.Sprintf(`model_provider = "agent_compose"
model = %q

[model_providers.agent_compose]
name = "agent-compose"
base_url = %q
env_key = %q
wire_api = %q
request_max_retries = 30
stream_max_retries = 50
stream_idle_timeout_ms = 120000

[shell_environment_policy]
inherit = "all"

[history]
persistence = "save-all"
`, model, baseURL, llmKeyEnvVar, wireAPI)
	out := head
	if managed != "" {
		out += "\n" + managed + "\n"
	}
	if err := os.WriteFile(path, []byte(out), 0o644); err != nil {
		return fmt.Errorf("write codex config: %w", err)
	}
	return nil
}

func writeCodexMCPConfig(home string, mcps []*agentcomposev2.MCPServerSpec) error {
	path := codexConfigPath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("create codex config dir: %w", err)
	}
	existing, _ := os.ReadFile(path)
	managed := buildCodexManagedMCPBlock(mcps)
	merged := replaceManagedTextBlock(string(existing), codexManagedMCPStart, codexManagedMCPEnd, managed)
	if strings.TrimSpace(merged) == "" {
		if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
			return fmt.Errorf("remove codex config: %w", err)
		}
		return nil
	}
	if err := os.WriteFile(path, []byte(merged), 0o644); err != nil {
		return fmt.Errorf("write codex mcp config: %w", err)
	}
	return nil
}

func buildCodexManagedMCPBlock(mcps []*agentcomposev2.MCPServerSpec) string {
	if len(mcps) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString(codexManagedMCPStart)
	b.WriteString("\n")
	sorted := append([]*agentcomposev2.MCPServerSpec(nil), mcps...)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i].GetName() < sorted[j].GetName() })
	for _, mcp := range sorted {
		name := strings.TrimSpace(mcp.GetName())
		if name == "" {
			continue
		}
		fmt.Fprintf(&b, "[mcp_servers.%s]\n", name)
		if isRemoteMCP(mcp) {
			fmt.Fprintf(&b, "url = %q\n", strings.TrimSpace(mcp.GetUrl()))
			if hdrs := mcp.GetHeaders(); len(hdrs) > 0 {
				fmt.Fprintf(&b, "[mcp_servers.%s.http_headers]\n", name)
				for _, h := range hdrs {
					fmt.Fprintf(&b, "%s = %q\n", h.GetName(), h.GetValue())
				}
			}
		} else {
			fmt.Fprintf(&b, "command = %q\n", strings.TrimSpace(mcp.GetCommand()))
			if args := mcp.GetArgs(); len(args) > 0 {
				encoded, _ := json.Marshal(args)
				fmt.Fprintf(&b, "args = %s\n", string(encoded))
			}
			if env := mcp.GetEnv(); len(env) > 0 {
				fmt.Fprintf(&b, "[mcp_servers.%s.env]\n", name)
				for _, e := range env {
					fmt.Fprintf(&b, "%s = %q\n", e.GetName(), e.GetValue())
				}
			}
		}
	}
	b.WriteString(codexManagedMCPEnd)
	return b.String()
}

// ── opencode (JSON) ───────────────────────────────────────────────────────────

func openCodeConfigPath(home string) string {
	return filepath.Join(home, ".config", "opencode", "opencode.json")
}

func loadOpenCodeConfig(path string) (map[string]any, error) {
	payload := map[string]any{}
	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return payload, nil
		}
		return nil, err
	}
	if len(strings.TrimSpace(string(data))) == 0 {
		return payload, nil
	}
	if err := json.Unmarshal(data, &payload); err != nil {
		// Corrupt/foreign config: start fresh rather than fail the session.
		return map[string]any{}, nil
	}
	return payload, nil
}

func saveOpenCodeConfig(path string, payload map[string]any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("create opencode config dir: %w", err)
	}
	data, err := json.MarshalIndent(payload, "", "  ")
	if err != nil {
		return err
	}
	if err := os.WriteFile(path, append(data, '\n'), 0o644); err != nil {
		return fmt.Errorf("write opencode config: %w", err)
	}
	return nil
}

func writeOpenCodeRuntimeConfig(home string, llm *agentcomposev2.NodeLLMConfig) error {
	baseURL := strings.TrimRight(strings.TrimSpace(llm.GetEndpoint()), "/")
	if baseURL == "" {
		return nil
	}
	path := openCodeConfigPath(home)
	payload, err := loadOpenCodeConfig(path)
	if err != nil {
		return err
	}
	model := strings.TrimSpace(llm.GetModel())
	provider, _ := payload["provider"].(map[string]any)
	if provider == nil {
		provider = map[string]any{}
	}
	provider["agent-compose"] = map[string]any{
		"options": map[string]any{
			"baseURL": baseURL,
			"apiKey":  strings.TrimSpace(llm.GetApiKey()),
		},
	}
	payload["provider"] = provider
	if model != "" {
		payload["model"] = "agent-compose/" + model
	}
	return saveOpenCodeConfig(path, payload)
}

func writeOpenCodeMCPConfig(home string, mcps []*agentcomposev2.MCPServerSpec) error {
	path := openCodeConfigPath(home)
	payload, err := loadOpenCodeConfig(path)
	if err != nil {
		return err
	}
	mcpMap := map[string]any{}
	for _, mcp := range mcps {
		name := strings.TrimSpace(mcp.GetName())
		if name == "" {
			continue
		}
		if isRemoteMCP(mcp) {
			entry := map[string]any{"type": "remote", "url": strings.TrimSpace(mcp.GetUrl())}
			if hdrs := mcp.GetHeaders(); len(hdrs) > 0 {
				h := map[string]any{}
				for _, item := range hdrs {
					h[item.GetName()] = item.GetValue()
				}
				entry["headers"] = h
			}
			mcpMap[name] = entry
		} else {
			cmd := append([]string{strings.TrimSpace(mcp.GetCommand())}, mcp.GetArgs()...)
			entry := map[string]any{"type": "local", "command": cmd}
			if env := mcp.GetEnv(); len(env) > 0 {
				e := map[string]any{}
				for _, item := range env {
					e[item.GetName()] = item.GetValue()
				}
				entry["environment"] = e
			}
			mcpMap[name] = entry
		}
	}
	if len(mcpMap) == 0 {
		delete(payload, "mcp")
	} else {
		payload["mcp"] = mcpMap
	}
	return saveOpenCodeConfig(path, payload)
}

// ── claude (.mcp.json) ────────────────────────────────────────────────────────

// writeClaudeMCPConfig writes claude's MCP config to <home>/.mcp.json in the
// mcpServers shape claude-code reads. The LLM side for claude is env-based
// (llmEnv), so there is no separate claude LLM config file.
func writeClaudeMCPConfig(home string, mcps []*agentcomposev2.MCPServerSpec) error {
	path := filepath.Join(home, ".mcp.json")
	if len(mcps) == 0 {
		if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
			return fmt.Errorf("remove claude mcp config: %w", err)
		}
		return nil
	}
	servers := map[string]any{}
	for _, mcp := range mcps {
		name := strings.TrimSpace(mcp.GetName())
		if name == "" {
			continue
		}
		if isRemoteMCP(mcp) {
			entry := map[string]any{"type": "http", "url": strings.TrimSpace(mcp.GetUrl())}
			if hdrs := mcp.GetHeaders(); len(hdrs) > 0 {
				h := map[string]any{}
				for _, item := range hdrs {
					h[item.GetName()] = item.GetValue()
				}
				entry["headers"] = h
			}
			servers[name] = entry
		} else {
			entry := map[string]any{"command": strings.TrimSpace(mcp.GetCommand())}
			if args := mcp.GetArgs(); len(args) > 0 {
				entry["args"] = args
			}
			if env := mcp.GetEnv(); len(env) > 0 {
				e := map[string]any{}
				for _, item := range env {
					e[item.GetName()] = item.GetValue()
				}
				entry["env"] = e
			}
			servers[name] = entry
		}
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("create claude config dir: %w", err)
	}
	data, err := json.MarshalIndent(map[string]any{"mcpServers": servers}, "", "  ")
	if err != nil {
		return err
	}
	if err := os.WriteFile(path, append(data, '\n'), 0o644); err != nil {
		return fmt.Errorf("write claude mcp config: %w", err)
	}
	return nil
}

// ── skills / plugins sync ─────────────────────────────────────────────────────

// syncSkills syncs the desired set of skills into the session skills dir. Skills
// sourced from a local path are copied; git/url sources are cloned/fetched.
func (m *sessionManager) syncSkills(session *nodeSession, skills []*agentcomposev2.SkillSpec) error {
	if len(skills) == 0 {
		return nil
	}
	for _, skill := range skills {
		name := strings.TrimSpace(skill.GetName())
		if name == "" {
			continue
		}
		dest := filepath.Join(session.skillsDir, sanitizeSessionDir(name))
		if err := m.fetchResource(session, skillSource(skill), dest); err != nil {
			return fmt.Errorf("skill %s: %w", name, err)
		}
	}
	return nil
}

// syncPlugins fetches the desired set of plugins into the session plugins dir.
func (m *sessionManager) syncPlugins(session *nodeSession, plugins []*agentcomposev2.NodePluginSpec) error {
	if len(plugins) == 0 {
		return nil
	}
	for _, plugin := range plugins {
		name := strings.TrimSpace(plugin.GetName())
		if name == "" {
			continue
		}
		dest := filepath.Join(session.pluginsDir, sanitizeSessionDir(name))
		if err := m.fetchResource(session, resourceSource{url: strings.TrimSpace(plugin.GetUrl())}, dest); err != nil {
			return fmt.Errorf("plugin %s: %w", name, err)
		}
	}
	return nil
}

// resourceSource is a normalized fetch spec for a skill or plugin.
type resourceSource struct {
	url      string
	gitRef   string
	path     string
	username string
	password string
	token    string
}

func skillSource(skill *agentcomposev2.SkillSpec) resourceSource {
	return resourceSource{
		url:      strings.TrimSpace(skill.GetUrl()),
		gitRef:   strings.TrimSpace(skill.GetRef()),
		path:     strings.TrimSpace(skill.GetPath()),
		username: strings.TrimSpace(skill.GetUsername()),
		password: strings.TrimSpace(skill.GetPassword()),
		token:    strings.TrimSpace(skill.GetToken()),
	}
}

// fetchResource materializes a resource into dest. A local path is copied; a
// git URL (…\.git or ref set) is cloned; any other URL is treated as a git repo
// as well (the node has git; generic archive download can be added later).
func (m *sessionManager) fetchResource(session *nodeSession, src resourceSource, dest string) error {
	if src.path != "" {
		return copyTree(src.path, dest)
	}
	if src.url == "" {
		return nil
	}
	if info, err := os.Stat(dest); err == nil && info.IsDir() {
		// Already present (idempotent reconnect/re-apply).
		return nil
	}
	// Clone via git into dest.
	args := []string{"clone", "--depth", "1"}
	if src.gitRef != "" {
		args = append(args, "--branch", src.gitRef)
	}
	args = append(args, applyResourceCredentials(src), dest)
	return runNodeGit(session.baseCtx, "", args...)
}

func applyResourceCredentials(src resourceSource) string {
	url := src.url
	pass := src.password
	if pass == "" {
		pass = src.token
	}
	if src.username == "" && pass == "" {
		return url
	}
	// Best-effort basic-auth injection for http(s) URLs.
	for _, scheme := range []string{"https://", "http://"} {
		if strings.HasPrefix(url, scheme) {
			rest := strings.TrimPrefix(url, scheme)
			cred := src.username
			if pass != "" {
				cred += ":" + pass
			}
			return scheme + cred + "@" + rest
		}
	}
	return url
}

// copyTree recursively copies src into dest.
func copyTree(src, dest string) error {
	info, err := os.Stat(src)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return copyFile(src, dest, info)
	}
	entries, err := os.ReadDir(src)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(dest, 0o755); err != nil {
		return err
	}
	for _, entry := range entries {
		s := filepath.Join(src, entry.Name())
		d := filepath.Join(dest, entry.Name())
		if entry.IsDir() {
			if err := copyTree(s, d); err != nil {
				return err
			}
		} else {
			fi, err := entry.Info()
			if err != nil {
				return err
			}
			if err := copyFile(s, d, fi); err != nil {
				return err
			}
		}
	}
	return nil
}

func copyFile(src, dest string, info os.FileInfo) error {
	data, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
		return err
	}
	return os.WriteFile(dest, data, info.Mode().Perm())
}

// ── shared helpers ────────────────────────────────────────────────────────────

func isRemoteMCP(mcp *agentcomposev2.MCPServerSpec) bool {
	if strings.EqualFold(strings.TrimSpace(mcp.GetType()), "local") {
		return false
	}
	if strings.TrimSpace(mcp.GetCommand()) != "" {
		return false
	}
	return strings.TrimSpace(mcp.GetUrl()) != ""
}

func normalizeWireAPI(protocol string) string {
	switch strings.ToLower(strings.TrimSpace(protocol)) {
	case "chat", "chat_completions", "chat-completions":
		return "chat"
	case "responses", "":
		return "responses"
	default:
		return strings.ToLower(strings.TrimSpace(protocol))
	}
}

// replaceManagedTextBlock replaces the text between start and end markers
// (inclusive) with block. When the markers are absent, block is appended. When
// block is empty, the managed section is removed.
func replaceManagedTextBlock(existing, start, end, block string) string {
	s := strings.Index(existing, start)
	e := strings.Index(existing, end)
	if s >= 0 && e > s {
		before := existing[:s]
		after := existing[e+len(end):]
		if block == "" {
			return strings.TrimRight(before, "\n") + strings.TrimLeft(after, "\n")
		}
		return before + block + after
	}
	if block == "" {
		return existing
	}
	if strings.TrimSpace(existing) == "" {
		return block
	}
	return strings.TrimRight(existing, "\n") + "\n\n" + block + "\n"
}

// extractManagedTextBlock returns the managed block (inclusive of markers) from
// existing, or "" if absent.
func extractManagedTextBlock(existing, start, end string) string {
	s := strings.Index(existing, start)
	e := strings.Index(existing, end)
	if s >= 0 && e > s {
		return existing[s : e+len(end)]
	}
	return ""
}
