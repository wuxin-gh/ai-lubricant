// Package workspaces holds the git-provisioning helpers a node uses to lay down
// a session's working tree before the provider CLI runs against it.
//
// This is the trimmed, node-side subset of the original agent-compose
// pkg/workspaces: only the pure helpers the node agent calls remain
// (GitWorkspaceConfig, ApplyGitCredentials, HostWorkspaceInitialized,
// GitCloneArgs, GitCommitFetchArgs). The server-only Prepare* paths — which
// pulled in pkg/model and its driver/loader/storage closure — are intentionally
// dropped so the node binaries cross-compile with no daemon dependencies.
package workspaces

import (
	"fmt"
	"net/url"
	"os"
	"strings"
)

// GitWorkspaceTempDirName is the scratch dir a root clone lands in before being
// promoted. The node treats it (like .agent-compose) as non-user content when
// deciding whether a working tree is already initialized.
const GitWorkspaceTempDirName = ".agent-compose-git-clone"

// GitWorkspaceConfig describes how to provision a session's working tree from a
// git repository. It is populated from the NodeGitSpec on the wire.
type GitWorkspaceConfig struct {
	URL          string `json:"url"`
	Branch       string `json:"branch,omitempty"`
	Commit       string `json:"commit,omitempty"`
	Credential   string `json:"credential,omitempty"`
	Username     string `json:"username,omitempty"`
	Password     string `json:"password,omitempty"`
	CloneTarget  string `json:"path,omitempty"`
	CreateBranch bool   `json:"create_branch,omitempty"`
	NewBranch    string `json:"new_branch,omitempty"`
}

// HostWorkspaceInitialized reports whether workspaceRoot already holds a checkout
// (any entry other than the node's own runtime/scratch dirs), so a reconnect or
// recreate skips re-cloning.
func HostWorkspaceInitialized(workspaceRoot string) (bool, error) {
	entries, err := os.ReadDir(workspaceRoot)
	if err != nil {
		return false, fmt.Errorf("read workspace root: %w", err)
	}
	for _, entry := range entries {
		switch entry.Name() {
		case ".agent-compose", GitWorkspaceTempDirName:
			continue
		}
		return true, nil
	}
	return false, nil
}

// GitCloneArgs builds the `git clone` argument vector for a shallow clone of
// cloneURL into clonePath, honoring the requested branch.
func GitCloneArgs(cloneURL string, cfg GitWorkspaceConfig, clonePath string) []string {
	args := []string{"clone", "--depth", "1"}
	if branch := strings.TrimSpace(cfg.Branch); branch != "" {
		args = append(args, "--branch", branch)
	}
	args = append(args, cloneURL, clonePath)
	return args
}

// GitCommitFetchArgs builds the `git fetch` argument vector that pulls a single
// commit into a shallow clone.
func GitCommitFetchArgs(commit string) []string {
	return []string{"fetch", "--depth", "1", "origin", commit}
}

// ApplyGitCredentials injects basic-auth credentials into an http(s) clone URL
// when the config carries them and the URL does not already embed a userinfo
// component. Non-http URLs and already-authenticated URLs are returned as-is.
func ApplyGitCredentials(cloneURL string, cfg GitWorkspaceConfig) string {
	trimmedURL := strings.TrimSpace(cloneURL)
	if trimmedURL == "" {
		return ""
	}
	credential := strings.TrimSpace(cfg.Credential)
	if credential == "" {
		user := strings.TrimSpace(cfg.Username)
		pass := strings.TrimSpace(cfg.Password)
		if user != "" || pass != "" {
			credential = url.QueryEscape(user) + ":" + url.QueryEscape(pass)
		}
	}
	if credential == "" {
		return trimmedURL
	}
	if strings.Contains(trimmedURL, "@") {
		return trimmedURL
	}
	for _, prefix := range []string{"https://", "http://"} {
		if strings.HasPrefix(trimmedURL, prefix) {
			return prefix + credential + "@" + strings.TrimPrefix(trimmedURL, prefix)
		}
	}
	return trimmedURL
}
