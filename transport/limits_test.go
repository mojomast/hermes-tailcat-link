package transport

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestStalledConnectionAndOversize(t *testing.T) {
	cfg, k := configs(relay(t))
	server, err := Start(cfg, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.ReadAll(r.Body); err != nil {
			http.Error(w, "too large", 413)
			return
		}
		w.Write([]byte("healthy"))
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	client, err := NewClient(server.Address(), k)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	stalled, err := client.node.DialTCPPort(ctx, servicePort)
	if err != nil {
		t.Fatal("dial failed")
	}
	defer stalled.Close()
	if _, err = stalled.Write([]byte("POST / HTTP/1.1\r\nHost: peer.invalid\r\n")); err != nil {
		t.Fatal(err)
	}
	// A partial-header connection must not prevent a healthy request, and the
	// server must close it at its five-second header deadline.
	req, _ := http.NewRequestWithContext(ctx, "GET", "http://peer.invalid/", nil)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal("stalled caller blocked healthy request")
	}
	resp.Body.Close()
	stalled.SetReadDeadline(time.Now().Add(7 * time.Second))
	b := make([]byte, 4096)
	for {
		_, err = stalled.Read(b)
		if err != nil {
			break
		}
	}
	if err != io.EOF {
		t.Fatal("stalled header connection was not closed by server deadline")
	}
	req, _ = http.NewRequestWithContext(ctx, "POST", "http://peer.invalid/", strings.NewReader(strings.Repeat("x", (1<<20)+1)))
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal("oversize request did not produce bounded response")
	}
	defer resp.Body.Close()
	if resp.StatusCode != 413 {
		t.Fatalf("oversize status=%d", resp.StatusCode)
	}
}
