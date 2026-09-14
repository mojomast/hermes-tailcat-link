package transport

import (
	"context"
	"net/http"
	"testing"
	"time"

	"tailscale.com/types/key"
)

func TestUnknownClientAndShutdown(t *testing.T) {
	cfg, k := configs(relay(t))
	s, err := Start(cfg, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("ok")) }))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	bad, err := NewClient(s.Address(), key.NewNode())
	if err != nil {
		t.Fatal(err)
	}
	defer bad.Close()
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "GET", "http://peer.invalid/", nil)
	if resp, err := bad.Do(req); err == nil {
		resp.Body.Close()
		t.Fatal("unknown Tailcat key reached service")
	}
	good, err := NewClient(s.Address(), k)
	if err != nil {
		t.Fatal(err)
	}
	defer good.Close()
	req, _ = http.NewRequest("GET", "http://peer.invalid/", nil)
	resp, err := good.Do(req)
	if err != nil {
		t.Fatal("authorized client unavailable")
	}
	resp.Body.Close()
	s.Close()
	ctx2, cancel2 := context.WithTimeout(context.Background(), time.Second)
	defer cancel2()
	req, _ = http.NewRequestWithContext(ctx2, "GET", "http://peer.invalid/", nil)
	if resp, err := good.Do(req); err == nil {
		resp.Body.Close()
		t.Fatal("closed transport still served a task")
	}
}

func TestRedirectNeverFollowed(t *testing.T) {
	cfg, k := configs(relay(t))
	s, err := Start(cfg, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, "http://unrelated.invalid/", 302) }))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	c, err := NewClient(s.Address(), k)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	req, _ := http.NewRequest("GET", "http://peer.invalid/", nil)
	resp, err := c.Do(req)
	if resp != nil {
		resp.Body.Close()
	}
	if err == nil {
		t.Fatal("redirect accepted")
	}
}
