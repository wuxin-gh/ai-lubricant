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
	"regexp"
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
// recreate skips re-cloning. A missing directory is reported as "not initialized"
// (false, nil) rather than an error: a fresh session has no workDir yet, and the
// caller (provisionGit) will let `git clone` create it. Any other read failure is
// a genuine error the caller must surface.
func HostWorkspaceInitialized(workspaceRoot string) (bool, error) {
	entries, err := os.ReadDir(workspaceRoot)
	if err != nil {
		if os.IsNotExist(err) {
			return false, nil
		}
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

// ResetStaleWorkspace removes a workDir that holds no real checkout so a shallow
// clone has a clean target. It is the complement to HostWorkspaceInitialized: the
// caller has already confirmed the dir is NOT initialized, so the only content
// here is scratch (``.agent-compose`` / ``.agent-compose-git-clone``) or a partial
// clone left by a failed prior provision — never a real checkout. A missing dir is
// a no-op (git clone will create it).
func ResetStaleWorkspace(workspaceRoot string) error {
	if _, err := os.Stat(workspaceRoot); err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return fmt.Errorf("stat workspace root: %w", err)
	}
	if err := os.RemoveAll(workspaceRoot); err != nil {
		return fmt.Errorf("reset stale workspace %s: %w", workspaceRoot, err)
	}
	return nil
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

// redactURLUserInfo matches an http(s) URL's authority userinfo (everything
// between "scheme://" and the first "@" before the path/query/fragment) so it
// can be blanked without touching the rest of the URL or non-credential URLs.
var redactURLUserInfo = regexp.MustCompile(`([A-Za-z][A-Za-z0-9+.\-]*://)([^/?#]*)@`)

// RedactGitURL strips the userinfo (credentials) from every http(s) URL
// appearing in s, replacing the segment before the first "@" in the authority
// with "***". URLs without embedded credentials are returned unchanged. The
// node formats git errors through this so a clone URL carrying a proxy token
// (or any embedded PAT) never leaks into ack/error/log surfaces.
func RedactGitURL(s string) string {
	return redactURLUserInfo.ReplaceAllString(s, "${1}***@")
}
