package transport

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/tailscale/tailcat"
	"tailscale.com/envknob"
	"tailscale.com/net/netcheck"
	"tailscale.com/syncs"
	"tailscale.com/tailcfg"
	"tailscale.com/tstest/integration"
	"tailscale.com/types/key"
)

func TestMain(m *testing.M) {
	envknob.Setenv("IN_TS_TEST", "true")
	netcheck.HookStartCaptivePortalDetection.SetForTest(func(context.Context, *netcheck.Client, *tailcfg.DERPMap, tailcfg.DERPRegionID, func(bool)) (<-chan struct{}, func()) {
		return syncs.ClosedChan(), func() {}
	})
	os.Exit(m.Run())
}

func relay(t *testing.T) *tailcfg.DERPRegion {
	t.Helper()
	dm := integration.RunDERPAndSTUN(t, func(string, ...any) {}, "127.0.0.1")
	return dm.Regions[1]
}
func configs(region *tailcfg.DERPRegion) (Config, key.NodePrivate) {
	clientKey := key.NewNode()
	return Config{Key: key.NewNode(), PSK: tailcat.NewPresharedKey(), Region: region, Clients: []key.NodePublic{clientKey.Public()}}, clientKey
}
func TestPinnedEndpointAndRestart(t *testing.T) {
	cfg, k := configs(relay(t))
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("ready")) })
	s, err := Start(cfg, handler)
	if err != nil {
		t.Fatal(err)
	}
	addr := s.Address()
	c, err := NewClient(addr, k)
	if err != nil {
		t.Fatal(err)
	}
	req, _ := http.NewRequest("GET", "http://peer.invalid/", nil)
	r, err := c.Do(req)
	if err != nil {
		t.Fatal("connection failed")
	}
	r.Body.Close()
	escaped, _ := http.NewRequest("GET", "http://127.0.0.1:1/", nil)
	if _, err = c.Do(escaped); err == nil {
		t.Fatal("escaped pinned endpoint")
	}
	c.Close()
	s.Close()
	s, err = Start(cfg, handler)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	c, err = NewClient(addr, k)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	r, err = c.Do(req)
	if err != nil {
		t.Fatal("same saved address failed after restart")
	}
	r.Body.Close()
}
func TestDisabledAndMissingIdentity(t *testing.T) {
	if _, err := Start(Config{}, http.NotFoundHandler()); err == nil {
		t.Fatal("accepted missing prerequisites")
	}
	if _, err := NewClient("not-an-address", key.NewNode()); err == nil {
		t.Fatal("accepted invalid address")
	}
}

func fixture(t *testing.T, mode string, config map[string]string) (*exec.Cmd, io.WriteCloser, *bufio.Reader, string) {
	t.Helper()
	python := os.Getenv("HERMES_LINK_TEST_PYTHON")
	repo := os.Getenv("HERMES_LINK_TEST_REPO")
	if python == "" || repo == "" {
		t.Skip("set HERMES_LINK_TEST_PYTHON and HERMES_LINK_TEST_REPO for real Hermes integration")
	}
	script, err := filepath.Abs("../tests/hermes_fixture.py")
	if err != nil {
		t.Fatal(err)
	}
	home := t.TempDir()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, python, script)
	// Deliberately do not inherit provider credentials or live profile settings.
	cmd.Env = []string{"PATH=/usr/bin:/bin", "HOME=" + home, "HERMES_HOME=" + home, "PYTHONPATH=" + repo, "PYTHONUNBUFFERED=1"}
	cmd.Dir = home
	input, _ := cmd.StdinPipe()
	output, _ := cmd.StdoutPipe()
	// No raw diagnostics with possible credentials enter test logs.
	cmd.Stderr = io.Discard
	if err := cmd.Start(); err != nil {
		t.Fatal("fixture process start failed")
	}
	t.Cleanup(func() {
		input.Close()
		if cmd.ProcessState == nil {
			cmd.Process.Kill()
			cmd.Wait()
		}
	})
	config["mode"] = mode
	if err := json.NewEncoder(input).Encode(config); err != nil {
		t.Fatal(err)
	}
	return cmd, input, bufio.NewReader(output), home
}
func readJSON(t *testing.T, r *bufio.Reader) map[string]string {
	t.Helper()
	line, err := r.ReadBytes('\n')
	if err != nil {
		t.Fatal("fixture did not become ready")
	}
	var result map[string]string
	if json.Unmarshal(line, &result) != nil {
		t.Fatal("invalid fixture control response")
	}
	return result
}
func TestHermesA2ATask(t *testing.T) {
	tokenBytes := make([]byte, 32)
	rand.Read(tokenBytes)
	token := hex.EncodeToString(tokenBytes)
	worker, workerIn, workerOut, workerHome := fixture(t, "worker", map[string]string{"token": token})
	ready := readJSON(t, workerOut)
	upstream, err := url.Parse(ready["url"])
	if err != nil {
		t.Fatal("invalid local fixture URL")
	}
	cfg, k := configs(relay(t))
	proxy := httputil.NewSingleHostReverseProxy(upstream)
	s, err := Start(cfg, proxy)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	c, err := NewClient(s.Address(), k)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	// Outbound facade simulates the eventual profile-owned forwarding endpoint.
	// The real Hermes client resolves spark from its disposable config.yaml.
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		r.RequestURI = ""
		r.URL.Scheme = "http"
		r.URL.Host = "peer.invalid"
		resp, err := c.Do(r)
		if err != nil {
			http.Error(w, "link unavailable", 502)
			return
		}
		defer resp.Body.Close()
		for k, vs := range resp.Header {
			for _, v := range vs {
				w.Header().Add(k, v)
			}
		}
		w.WriteHeader(resp.StatusCode)
		io.Copy(w, resp.Body)
	}))
	defer local.Close()
	client, clientIn, clientOut, _ := fixture(t, "client", map[string]string{"token": token, "url": local.URL})
	clientIn.Close()
	result := readJSON(t, clientOut)
	if err := client.Wait(); err != nil {
		t.Fatal("Hermes client failed")
	}
	if !strings.Contains(result["result"], "configured test suite: PASS") {
		t.Fatal("task result missing")
	}
	executions, err := os.ReadFile(filepath.Join(workerHome, "workspace", "executions"))
	if err != nil || string(executions) != "1" {
		t.Fatal("task did not execute exactly once in fixture workspace")
	}
	req, _ := http.NewRequest("POST", "http://peer.invalid/", strings.NewReader(`{"jsonrpc":"2.0","method":"ListTasks","id":1}`))
	req.Header.Set("Authorization", "Bearer wrong")
	resp, err := c.Do(req)
	if err != nil {
		t.Fatal("auth probe transport failed")
	}
	resp.Body.Close()
	if resp.StatusCode != 401 {
		t.Fatal("wrong credential reached A2A")
	}
	workerIn.Close()
	if err := worker.Wait(); err != nil {
		t.Fatal("worker shutdown failed")
	}
}
