package transport

import (
	"encoding/json"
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
	regionPath := filepath.Join(tmp, "region.json")
	data, _ := json.Marshal(region)
	if err = os.WriteFile(regionPath, data, 0600); err != nil {
		t.Fatal(err)
	}
	helper := filepath.Join(tmp, "hermes-link-helper")
	build := exec.Command("go", "build", "-race", "-o", helper, "./cmd/hermes-link-helper")
	build.Dir = root
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("helper build: %v %s", err, out)
	}
	cmd := exec.Command(py, filepath.Join(root, "tests", "installed_flow.py"), repo, root, helper, regionPath)
	cmd.Env = append(os.Environ(), "TS_DEBUG_ALWAYS_USE_DERP=true")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("installed workflow: %v\n%s", err, out)
	}
	t.Log(string(out))
}
