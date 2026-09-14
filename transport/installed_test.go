package transport

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

// Real installed plugin journey. Local relay; no model provider/public relay.
func TestInstalledWorkflow(t *testing.T) {
	py := os.Getenv("HERMES_LINK_TEST_PYTHON")
	repo := os.Getenv("HERMES_LINK_TEST_REPO")
	if py == "" || repo == "" {
		t.Skip("set isolated Hermes checkout and Python for installed integration")
	}
	region := relay(t)
	root, err := filepath.Abs("..")
	if err != nil {
		t.Fatal(err)
	}
	tmp := t.TempDir()
	packageDir := os.Getenv("HERMES_LINK_TEST_PACKAGE_DIR")
	if packageDir == "" {
		packageDir = filepath.Join(tmp, "package")
		pack := exec.Command(py, filepath.Join(root, "scripts", "package.py"), packageDir)
		if out, err := pack.CombinedOutput(); err != nil {
			t.Fatalf("package: %v %s", err, out)
		}
	}
	manifestBytes, err := os.ReadFile(filepath.Join(packageDir, "manifest.json"))
	if err != nil {
		t.Fatal(err)
	}
	var manifest struct {
		Revision string            `json:"revision"`
		Files    map[string]string `json:"files"`
	}
	if err = json.Unmarshal(manifestBytes, &manifest); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"hermes-tailcat-link.bundle", "hermes-tailcat-link-source.tar.gz"} {
		b, e := os.ReadFile(filepath.Join(packageDir, name))
		if e != nil {
			t.Fatal(e)
		}
		if fmt.Sprintf("%x", sha256.Sum256(b)) != manifest.Files[name] {
			t.Fatal("artifact hash mismatch", name)
		}
	}
	head := exec.Command("git", "-C", root, "rev-parse", "HEAD")
	headBytes, err := head.Output()
	if err != nil || string(headBytes) != manifest.Revision+"\n" {
		t.Fatal("candidate revision mismatch")
	}
	distribution := filepath.Join(tmp, "distribution")
	clone := exec.Command("git", "clone", filepath.Join(packageDir, "hermes-tailcat-link.bundle"), distribution)
	if out, err := clone.CombinedOutput(); err != nil {
		t.Fatalf("clone package: %v %s", err, out)
	}
	restored, e := exec.Command("git", "-C", distribution, "rev-parse", "HEAD").Output()
	if e != nil || string(restored) != manifest.Revision+"\n" {
		t.Fatal("restored revision mismatch")
	}
	regionPath := filepath.Join(tmp, "region.json")
	data, _ := json.Marshal(region)
	if err = os.WriteFile(regionPath, data, 0600); err != nil {
		t.Fatal(err)
	}
	helper := filepath.Join(tmp, "hermes-link-helper")
	build := exec.Command("go", "build", "-race", "-o", helper, "./cmd/hermes-link-helper")
	build.Dir = distribution
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("helper build: %v %s", err, out)
	}
	binary, e := os.ReadFile(helper)
	if e != nil {
		t.Fatal(e)
	}
	t.Logf("Candidate=%s package=%s helper-sha256=%x race=true", manifest.Revision, packageDir, sha256.Sum256(binary))
	cmd := exec.Command(py, filepath.Join(distribution, "tests", "installed_flow.py"), repo, distribution, helper, regionPath)
	cmd.Env = append(os.Environ(), "TS_DEBUG_ALWAYS_USE_DERP=true")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("installed workflow: %v\n%s", err, out)
	}
	t.Log(string(out))
}
