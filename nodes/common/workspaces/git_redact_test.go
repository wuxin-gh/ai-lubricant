package workspaces

import "testing"

// RedactGitURL must blank the userinfo of an http(s) URL while leaving the
// host, path, and query intact — the proxy token embedded as userinfo must
// never reach git error / ack / log surfaces.
func TestRedactGitURLBlanksUserinfo(t *testing.T) {
	cases := map[string]string{
		"http://tok@127.0.0.1:8003/api/v1/public/nodes/git/":                "http://***@127.0.0.1:8003/api/v1/public/nodes/git/",
		"https://user:pat@gitea.example.com/owner/repo.git/info/refs":       "https://***@gitea.example.com/owner/repo.git/info/refs",
		"https://tok@gitlab.com/group/repo":                                 "https://***@gitlab.com/group/repo",
		"plain error: fatal: could not read Username":                      "plain error: fatal: could not read Username",
		"http://127.0.0.1:8003/api/v1/public/nodes/git/":                    "http://127.0.0.1:8003/api/v1/public/nodes/git/",
		"clone --depth 1 http://tok@host/repo.git /workdir failed":          "clone --depth 1 http://***@host/repo.git /workdir failed",
	}
	for in, want := range cases {
		if got := RedactGitURL(in); got != want {
			t.Errorf("RedactGitURL(%q) = %q, want %q", in, got, want)
		}
	}
}

// A URL with no userinfo is left unchanged, including one whose path or query
// contains an "@" (the redactor only touches the authority, never the path).
func TestRedactGitURLLeavesNonCredentialURLsAlone(t *testing.T) {
	cases := map[string]string{
		"http://127.0.0.1:8003/api/v1/public/nodes/git/info/refs?service=git-upload-pack": "http://127.0.0.1:8003/api/v1/public/nodes/git/info/refs?service=git-upload-pack",
		"https://example.com/path/with/@/segments": "https://example.com/path/with/@/segments",
		"ssh://git@example.com/repo.git":            "ssh://***@example.com/repo.git",
	}
	// Note: ssh:// is matched too — any "scheme://" with a userinfo segment is
	// redacted. That is acceptable: the node only ever clones http(s) here, and
	// redacting an ssh URL's user is harmless.
	for in, want := range cases {
		if got := RedactGitURL(in); got != want {
			t.Errorf("RedactGitURL(%q) = %q, want %q", in, got, want)
		}
	}
}

// Multiple credential-bearing URLs in one string are all redacted.
func TestRedactGitURLReplacesAllOccurrences(t *testing.T) {
	in := "clone http://tok@host/a.git && fetch http://tok@host/b.git"
	want := "clone http://***@host/a.git && fetch http://***@host/b.git"
	if got := RedactGitURL(in); got != want {
		t.Errorf("RedactGitURL(%q) = %q, want %q", in, got, want)
	}
}
