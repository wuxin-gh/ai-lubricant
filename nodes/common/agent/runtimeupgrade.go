package agent

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	agentcomposev2 "model-api/nodes/common/proto/agentcompose/v2"
)

const runtimeDirName = "runtime"

// RuntimeDir is the node-managed JavaScript runtime directory. It lives beside
// the persisted node config (not beside the executable) so service accounts and
// Program Files installs remain writable on Windows.
func RuntimeDir() (string, error) {
	dir, err := stateDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, runtimeDirName), nil
}

// RuntimeCommand resolves the managed runtime first, then falls back to a
// legacy globally-installed agent-compose-runtime command. args are appended to
// whichever launcher is selected.
func RuntimeCommand(ctx context.Context, args ...string) (*exec.Cmd, error) {
	managed, err := RuntimeDir()
	if err == nil {
		cli := filepath.Join(managed, "dist", "cli.js")
		if info, statErr := os.Stat(cli); statErr == nil && !info.IsDir() {
			node, lookErr := LookPath(nodeBinary())
			if lookErr != nil {
				return nil, fmt.Errorf("node runtime is installed but Node.js is missing: %w", lookErr)
			}
			return exec.CommandContext(ctx, node, append([]string{cli}, args...)...), nil
		}
	}
	legacy, err := LookPath("agent-compose-runtime")
	if err != nil {
		return nil, fmt.Errorf("agent-compose-runtime not found on node: %w", err)
	}
	return exec.CommandContext(ctx, legacy, args...), nil
}

func nodeBinary() string {
	if runtime.GOOS == "windows" {
		return "node.exe"
	}
	return "node"
}

// ManagedRuntimeVersion probes the node-managed runtime without depending on a
// global npm shim. Empty means no usable managed runtime is installed.
func ManagedRuntimeVersion(ctx context.Context) string {
	dir, err := RuntimeDir()
	if err != nil {
		return ""
	}
	cli := filepath.Join(dir, "dist", "cli.js")
	if _, err := os.Stat(cli); err != nil {
		return ""
	}
	node, err := LookPath(nodeBinary())
	if err != nil {
		return ""
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	out, err := exec.CommandContext(cctx, node, cli, "--version").CombinedOutput()
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(out))
}

// RuntimeUpgrade installs a platform runtime archive into the node-managed
// directory. Extraction happens in a sibling staging directory; the old runtime
// is retained until the staged package has passed structural validation.
func RuntimeUpgrade(ctx context.Context, spec *agentcomposev2.NodeRuntimeUpgrade, log *slog.Logger) error {
	if log == nil {
		log = slog.Default()
	}
	if spec == nil {
		return fmt.Errorf("runtime-upgrade: nil spec")
	}
	url := strings.TrimSpace(spec.GetDownloadUrl())
	if url == "" {
		return fmt.Errorf("runtime-upgrade: download_url is required")
	}
	target, err := RuntimeDir()
	if err != nil {
		return fmt.Errorf("runtime-upgrade: resolve install dir: %w", err)
	}
	parent := filepath.Dir(target)
	if err := os.MkdirAll(parent, 0o755); err != nil {
		return fmt.Errorf("runtime-upgrade: prepare install dir: %w", err)
	}
	archivePath := target + ".tar.gz.new"
	stage := target + ".new"
	backup := target + ".old"
	_ = os.Remove(archivePath)
	_ = os.RemoveAll(stage)
	defer os.Remove(archivePath)

	log.Info("runtime-upgrade: downloading", "target_version", spec.GetTargetVersion(), "download_url", url, "proxy_mode", spec.GetProxyMode())
	pspec := proxySpec{
		mode:      strings.TrimSpace(spec.GetProxyMode()),
		url:       strings.TrimSpace(spec.GetProxyUrl()),
		urlPrefix: strings.TrimSpace(spec.GetProxyUrlPrefix()),
	}
	if err := downloadTo(ctx, url, archivePath, pspec); err != nil {
		return err
	}
	if want := strings.TrimSpace(spec.GetSha256()); want != "" {
		if err := verifySHA256(archivePath, want); err != nil {
			return err
		}
	}
	if err := extractRuntimeArchive(archivePath, stage); err != nil {
		_ = os.RemoveAll(stage)
		return err
	}
	if _, err := os.Stat(filepath.Join(stage, "dist", "cli.js")); err != nil {
		_ = os.RemoveAll(stage)
		return fmt.Errorf("runtime-upgrade: archive is missing runtime/dist/cli.js")
	}

	_ = os.RemoveAll(backup)
	if _, err := os.Stat(target); err == nil {
		if err := os.Rename(target, backup); err != nil {
			_ = os.RemoveAll(stage)
			return fmt.Errorf("runtime-upgrade: preserve current runtime: %w", err)
		}
	}
	if err := os.Rename(stage, target); err != nil {
		if _, backupErr := os.Stat(backup); backupErr == nil {
			_ = os.Rename(backup, target)
		}
		return fmt.Errorf("runtime-upgrade: activate staged runtime: %w", err)
	}
	_ = os.RemoveAll(backup)
	log.Info("runtime-upgrade: installed", "path", target, "target_version", spec.GetTargetVersion())
	return nil
}

func extractRuntimeArchive(archivePath, stage string) error {
	f, err := os.Open(archivePath)
	if err != nil {
		return fmt.Errorf("runtime-upgrade: open archive: %w", err)
	}
	defer f.Close()
	gz, err := gzip.NewReader(f)
	if err != nil {
		return fmt.Errorf("runtime-upgrade: read gzip: %w", err)
	}
	defer gz.Close()
	if err := os.MkdirAll(stage, 0o755); err != nil {
		return err
	}
	root := filepath.Clean(stage)
	tr := tar.NewReader(gz)
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return fmt.Errorf("runtime-upgrade: read tar: %w", err)
		}
		name := filepath.Clean(filepath.FromSlash(hdr.Name))
		parts := strings.Split(name, string(filepath.Separator))
		if len(parts) == 0 || parts[0] != runtimeDirName {
			return fmt.Errorf("runtime-upgrade: archive entry must be under runtime/: %s", hdr.Name)
		}
		rel := filepath.Join(parts[1:]...)
		dest := filepath.Join(root, rel)
		if dest != root && !strings.HasPrefix(dest, root+string(filepath.Separator)) {
			return fmt.Errorf("runtime-upgrade: archive entry escapes install dir: %s", hdr.Name)
		}
		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(dest, 0o755); err != nil {
				return err
			}
		case tar.TypeReg, tar.TypeRegA:
			if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
				return err
			}
			out, err := os.OpenFile(dest, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, os.FileMode(hdr.Mode)&0o777)
			if err != nil {
				return err
			}
			_, copyErr := io.Copy(out, tr)
			closeErr := out.Close()
			if copyErr != nil {
				return copyErr
			}
			if closeErr != nil {
				return closeErr
			}
		case tar.TypeSymlink, tar.TypeLink:
			return fmt.Errorf("runtime-upgrade: links are not allowed in runtime archives: %s", hdr.Name)
		}
	}
	return nil
}
