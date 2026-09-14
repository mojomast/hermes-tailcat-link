package transport

import (
	"context"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestConnectionSaturationRecovers(t *testing.T) {
	cfg, k := configs(relay(t))
	s, err := Start(cfg, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("ok")) }))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	c, err := NewClient(s.Address(), k)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	var held []net.Conn
	defer func() {
		for _, conn := range held {
			conn.Close()
		}
	}()
	for i := 0; i < 16; i++ {
		conn, e := c.node.DialTCPPort(ctx, servicePort)
		if e != nil {
			t.Fatal("quota setup", i, e)
		}
		held = append(held, conn)
		if _, e = conn.Write([]byte("GET / HTTP/1.1\r\nHost: peer.invalid\r\n")); e != nil {
			t.Fatal(e)
		}
	}
	extra, err := c.node.DialTCPPort(ctx, servicePort)
	if err == nil {
		extra.SetReadDeadline(time.Now().Add(time.Second))
		_, err = extra.Read(make([]byte, 1))
		extra.Close()
		if err == nil {
			t.Fatal("overflow remained open")
		}
		if ne, ok := err.(net.Error); ok && ne.Timeout() {
			t.Fatal("overflow queued instead of bounded refusal")
		}
	}
	for _, conn := range held {
		conn.Close()
	}
	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) {
		req, _ := http.NewRequestWithContext(ctx, "GET", "http://peer.invalid/", nil)
		resp, e := c.Do(req)
		if e == nil {
			resp.Body.Close()
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("transport failed to recover after saturation")
}
