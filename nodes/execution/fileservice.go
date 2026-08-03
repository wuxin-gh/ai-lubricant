package main

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// archivePath is the reserved file-service route that streams a gzipped tar of
// the session workspace. The server pulls it through the reverse-proxy tunnel to
// collect artifacts back (CollectSessionArtifacts). A "path" query scopes the
// archive to a subdirectory of the workspace (empty = whole tree).
const archivePath = "/__archive__"

// fileService is a per-session HTTP endpoint that browses, downloads, and
// uploads files under the session's working directory. It is the node-local
// "files" service the server reaches through the reverse-proxy tunnel; the
// server never touches the node's disk directly.
//
// All paths are confined to the session work dir: a request path is cleaned and
// rejected if it escapes the root. The service binds to loopback on an ephemeral
// port — it is only ever reached via the tunnel, never exposed directly.
type fileService struct {
	root   string
	server *http.Server
	addr   string
}

// startFileService binds a loopback file server rooted at workDir and returns
// it. The caller records addr as the session's "files" service endpoint and
// closes the service when the session ends.
func startFileService(workDir string) (*fileService, error) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, fmt.Errorf("bind file service: %w", err)
	}
	fs := &fileService{
		root: workDir,
		addr: "http://" + listener.Addr().String(),
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/", fs.handle)
	fs.server = &http.Server{Handler: mux, ReadHeaderTimeout: 10 * time.Second}
	go func() { _ = fs.server.Serve(listener) }()
	return fs, nil
}

// endpoint is the loopback base URL the tunnel handler forwards "files"
// requests to.
func (fs *fileService) endpoint() string {
	if fs == nil {
		return ""
	}
	return fs.addr
}

// stop shuts the file server down. Safe to call once when the session ends.
func (fs *fileService) stop() {
	if fs == nil || fs.server == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_ = fs.server.Shutdown(ctx)
}

// resolve maps a request path to an absolute path under root, rejecting any
// path that escapes the root (path traversal guard).
func (fs *fileService) resolve(reqPath string) (string, error) {
	clean := filepath.Clean("/" + strings.TrimPrefix(reqPath, "/"))
	abs := filepath.Join(fs.root, filepath.FromSlash(clean))
	rel, err := filepath.Rel(fs.root, abs)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("path %q escapes the session workspace", reqPath)
	}
	return abs, nil
}

func (fs *fileService) handle(w http.ResponseWriter, r *http.Request) {
	// Reserved archive route: stream the workspace (or a subdir) as tar.gz.
	if r.URL.Path == archivePath {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		fs.handleArchive(w, r)
		return
	}
	abs, err := fs.resolve(r.URL.Path)
	if err != nil {
		http.Error(w, err.Error(), http.StatusForbidden)
		return
	}
	switch r.Method {
	case http.MethodGet:
		fs.handleGet(w, abs)
	case http.MethodPut, http.MethodPost:
		fs.handlePut(w, r, abs)
	case http.MethodDelete:
		fs.handleDelete(w, abs)
	default:
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
	}
}

// handleGet serves a file's bytes, or a JSON directory listing when the target
// is a directory.
func (fs *fileService) handleGet(w http.ResponseWriter, abs string) {
	info, err := os.Stat(abs)
	if err != nil {
		http.Error(w, err.Error(), http.StatusNotFound)
		return
	}
	if info.IsDir() {
		fs.listDir(w, abs)
		return
	}
	f, err := os.Open(abs)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	defer func() { _ = f.Close() }()
	w.Header().Set("Content-Type", "application/octet-stream")
	http.ServeContent(w, &http.Request{Header: http.Header{}}, filepath.Base(abs), info.ModTime(), f)
}

type fileEntry struct {
	Name  string `json:"name"`
	Size  int64  `json:"size"`
	IsDir bool   `json:"is_dir"`
}

func (fs *fileService) listDir(w http.ResponseWriter, abs string) {
	entries, err := os.ReadDir(abs)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	out := make([]fileEntry, 0, len(entries))
	for _, e := range entries {
		info, err := e.Info()
		if err != nil {
			continue
		}
		out = append(out, fileEntry{Name: e.Name(), Size: info.Size(), IsDir: e.IsDir()})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(out)
}

// handlePut writes the request body to the target path, creating parent dirs.
func (fs *fileService) handlePut(w http.ResponseWriter, r *http.Request, abs string) {
	if err := os.MkdirAll(filepath.Dir(abs), 0o755); err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	f, err := os.Create(abs)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	defer func() { _ = f.Close() }()
	if _, err := io.Copy(f, r.Body); err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func (fs *fileService) handleDelete(w http.ResponseWriter, abs string) {
	if abs == fs.root {
		http.Error(w, "refusing to delete the workspace root", http.StatusForbidden)
		return
	}
	if err := os.RemoveAll(abs); err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// handleArchive streams the workspace (or the subdir named by ?path=) as a
// gzipped tar. The server pulls it back through the reverse-proxy tunnel to
// collect a session's produced artifacts — no separate upload frame protocol.
// The subdir is resolved through the same traversal guard as file access; the
// per-session .agent-compose runtime dir is skipped (it holds editor state, not
// user artifacts).
func (fs *fileService) handleArchive(w http.ResponseWriter, r *http.Request) {
	root := fs.root
	if sub := strings.TrimSpace(r.URL.Query().Get("path")); sub != "" {
		abs, err := fs.resolve(sub)
		if err != nil {
			http.Error(w, err.Error(), http.StatusForbidden)
			return
		}
		root = abs
	}
	info, err := os.Stat(root)
	if err != nil {
		http.Error(w, err.Error(), http.StatusNotFound)
		return
	}
	if !info.IsDir() {
		http.Error(w, "archive path must be a directory", http.StatusBadRequest)
		return
	}
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("Content-Disposition", `attachment; filename="workspace.tar.gz"`)

	gz := gzip.NewWriter(w)
	defer func() { _ = gz.Close() }()
	tw := tar.NewWriter(gz)
	defer func() { _ = tw.Close() }()

	_ = filepath.WalkDir(root, func(path string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil // skip unreadable entries rather than aborting the whole archive
		}
		rel, err := filepath.Rel(root, path)
		if err != nil || rel == "." {
			return nil
		}
		// Skip the node's per-session runtime dir; it is editor state, not artifacts.
		if rel == ".agent-compose" || strings.HasPrefix(rel, ".agent-compose"+string(filepath.Separator)) {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		fi, err := d.Info()
		if err != nil {
			return nil
		}
		// Symlinks are archived as their link target string; regular files/dirs only.
		linkTarget := ""
		if fi.Mode()&os.ModeSymlink != 0 {
			linkTarget, _ = os.Readlink(path)
		}
		hdr, err := tar.FileInfoHeader(fi, linkTarget)
		if err != nil {
			return nil
		}
		hdr.Name = filepath.ToSlash(rel)
		if d.IsDir() {
			hdr.Name += "/"
		}
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		if !fi.Mode().IsRegular() {
			return nil
		}
		f, err := os.Open(path)
		if err != nil {
			return nil
		}
		defer func() { _ = f.Close() }()
		_, _ = io.Copy(tw, f)
		return nil
	})
}
