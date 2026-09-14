// hermes-link-helper: private stdio control only. Never print request data/errors.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/tailscale/tailcat"
	"golang.org/x/net/netutil"
	"hermes-tailcat-link/transport"
	"tailscale.com/tailcfg"
	"tailscale.com/types/key"
)

const version = 1
const maxBody = 1 << 20

type controlError string

func (e controlError) Error() string { return string(e) }

type request struct {
	V          int                  `json:"v"`
	Op         string               `json:"op"`
	ID         string               `json:"id"`
	Key        key.NodePrivate      `json:"key"`
	PSK        tailcat.PresharedKey `json:"psk"`
	Region     *tailcfg.DERPRegion  `json:"region"`
	RegionID   int                  `json:"region_id"`
	MapURL     string               `json:"map_url"`
	Peer       key.NodePublic       `json:"peer"`
	Address    tailcat.Addr         `json:"address"`
	Target     string               `json:"target"`
	LocalToken string               `json:"local_token"`
	Token      string               `json:"token"`
	Enrollment bool                 `json:"enrollment"`
	TTL        int                  `json:"ttl"`
	Path       string               `json:"path"`
	Body       json.RawMessage      `json:"body"`
}
type owned struct {
	close  func()
	server *transport.Server
}

var services = map[string]owned{}
var localHTTP = &http.Client{Timeout: 100 * time.Second, Transport: &http.Transport{Proxy: nil, MaxConnsPerHost: 8, MaxIdleConns: 8}, CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("redirect refused") }}

func same(a, b string) bool { return a != "" && subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1 }
func allowedPath(p string) bool {
	return p == "/" || p == "/.well-known/agent-card.json" || p == "/.well-known/agent.json"
}
func fail(w http.ResponseWriter, status int) { http.Error(w, "link request refused", status) }
func forward(w http.ResponseWriter, resp *http.Response, err error) {
	if err != nil {
		fail(w, 502)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		fail(w, 502)
		return
	}
	// Bounded transfer with backpressure, no full response buffering.
	w.Header().Set("Content-Type", resp.Header.Get("Content-Type"))
	w.WriteHeader(resp.StatusCode)
	io.Copy(w, io.LimitReader(resp.Body, 8<<20))
}
func handlerLimit(h http.Handler) http.Handler {
	slots := make(chan struct{}, 8)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			fail(w, 429)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, maxBody)
		h.ServeHTTP(w, r)
	})
}
func command(q request) (any, error) {
	if q.V != version {
		return nil, errors.New("version")
	}
	switch q.Op {
	case "hello":
		return map[string]any{"version": version, "tailcat": "v0.6.0"}, nil
	case "identity":
		k := key.NewNode()
		p := tailcat.NewPresharedKey()
		return map[string]any{"key": k, "public": k.Public(), "psk": p}, nil
	case "region":
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		var opts []any
		if q.MapURL != "" {
			opts = append(opts, tailcat.DERPMapURL(q.MapURL))
		}
		dm, err := tailcat.FetchDERPMap(ctx, opts...)
		if err != nil {
			return nil, err
		}
		region := dm.Regions[tailcfg.DERPRegionID(q.RegionID)]
		if region == nil {
			return nil, errors.New("region missing")
		}
		return region, nil
	case "close":
		if s, ok := services[q.ID]; ok {
			s.close()
			delete(services, q.ID)
		}
		return map[string]bool{"closed": true}, nil
	case "status":
		result := map[string]string{}
		for id, s := range services {
			if s.server != nil {
				result[id] = s.server.PathStatus()
			} else {
				result[id] = "unknown"
			}
		}
		return result, nil
	case "receive":
		if _, ok := services[q.ID]; ok {
			return nil, errors.New("duplicate")
		}
		u, err := url.Parse(q.Target)
		if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.User != nil || q.LocalToken == "" {
			return nil, errors.New("target")
		}
		if q.Enrollment && (q.TTL < 1 || q.TTL > 900) {
			return nil, errors.New("expiry")
		}
		var s *transport.Server
		ready := make(chan struct{})
		h := handlerLimit(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			select {
			case <-ready:
			case <-r.Context().Done():
				return
			}
			if s == nil {
				fail(w, 503)
				return
			}
			// Every task/ACK engine has exactly ONE allowed client key.
			// Bootstrap does not assert an authenticated persistent identity.
			identity := ""
			if !q.Enrollment {
				identity = q.Peer.String()
			}
			if q.Enrollment {
				if r.Method != "POST" || (r.URL.Path != "/enroll" && r.URL.Path != "/ack") {
					fail(w, 404)
					return
				}
			} else if (!allowedPath(r.URL.Path) && r.URL.Path != "/ack") || !same(r.Header.Get("Authorization"), "Bearer "+q.Token) {
				fail(w, 401)
				return
			}
			data, err := io.ReadAll(r.Body)
			if err != nil {
				fail(w, 413)
				return
			}
			target := q.Target + r.URL.Path
			req, err := http.NewRequestWithContext(r.Context(), r.Method, target, bytes.NewReader(data))
			if err != nil {
				fail(w, 400)
				return
			}
			req.Header.Set("Authorization", "Bearer "+q.Token)
			req.Header.Set("X-Link-Control", q.LocalToken)
			req.Header.Set("X-Link-Identity", identity)
			req.Header.Set("Content-Type", "application/json")
			resp, err := localHTTP.Do(req)
			forward(w, resp, err)
		}))
		cfg := transport.Config{Key: q.Key, PSK: q.PSK, Region: q.Region, Enrollment: q.Enrollment}
		if !q.Enrollment {
			if q.Peer.IsZero() || q.Token == "" {
				return nil, errors.New("peer")
			}
			cfg.Clients = []key.NodePublic{q.Peer}
		}
		s, err = transport.Start(cfg, h)
		close(ready)
		if err != nil {
			return nil, err
		}
		closeFn := func() { s.Close() }
		if q.Enrollment {
			timer := time.AfterFunc(time.Duration(q.TTL)*time.Second, func() { s.Close() })
			closeFn = func() { timer.Stop(); s.Close() }
		}
		services[q.ID] = owned{close: closeFn, server: s}
		return map[string]any{"address": s.Address()}, nil
	case "forward":
		if _, ok := services[q.ID]; ok || q.Token == "" || q.LocalToken == "" {
			return nil, errors.New("forward configuration")
		}
		c, err := transport.NewClient(q.Address, q.Key)
		if err != nil {
			return nil, err
		}
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			c.Close()
			return nil, err
		}
		var mu sync.Mutex
		closed := false
		resets := 0
		h := handlerLimit(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !same(r.Header.Get("Authorization"), "Bearer "+q.LocalToken) || !allowedPath(r.URL.Path) {
				fail(w, 401)
				return
			}
			data, err := io.ReadAll(r.Body)
			if err != nil {
				fail(w, 413)
				return
			}
			req, _ := http.NewRequestWithContext(r.Context(), r.Method, "http://peer.invalid"+r.URL.Path, bytes.NewReader(data))
			req.Header.Set("Authorization", "Bearer "+q.Token)
			req.Header.Set("Content-Type", "application/json")
			mu.Lock()
			if closed {
				mu.Unlock()
				fail(w, 503)
				return
			}
			current := c
			mu.Unlock()
			resp, err := current.Do(req)
			if err != nil {
				// A restarted receiver may invalidate the old engine's sessions.
				// Recreate ONLY for future requests. Never replay this request.
				mu.Lock()
				if !closed && c == current && resets < 3 {
					resets++
					if replacement, e := transport.NewClient(q.Address, q.Key); e == nil {
						c = replacement
						current.Close()
					}
				}
				mu.Unlock()
			}
			forward(w, resp, err)
		}))
		server := &http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 30 * time.Second, WriteTimeout: 110 * time.Second, IdleTimeout: 10 * time.Second, MaxHeaderBytes: 16384}
		go server.Serve(netutil.LimitListener(ln, 16))
		services[q.ID] = owned{close: func() {
			mu.Lock()
			closed = true
			c.Close()
			mu.Unlock()
			server.Close()
			ln.Close()
		}}
		return map[string]string{"url": "http://" + ln.Addr().String()}, nil
	case "exchange":
		if q.Path != "/enroll" && q.Path != "/ack" {
			return nil, errors.New("path")
		}
		c, err := transport.NewClient(q.Address, q.Key)
		if err != nil {
			return nil, err
		}
		defer c.Close()
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		req, _ := http.NewRequestWithContext(ctx, "POST", "http://peer.invalid"+q.Path, bytes.NewReader(q.Body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+q.Token)
		resp, err := c.Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 {
			return nil, controlError(fmt.Sprintf("enrollment endpoint refused HTTP %d", resp.StatusCode))
		}
		var result any
		err = json.NewDecoder(io.LimitReader(resp.Body, 65536)).Decode(&result)
		return result, err
	default:
		return nil, errors.New("unknown operation")
	}
}
func main() {
	// A version probe performs no networking and needs no profile.
	if len(os.Args) == 2 && os.Args[1] == "--version" {
		os.Stdout.WriteString("hermes-link-helper/1 tailcat/v0.6.0\n")
		return
	}
	defer func() {
		for _, s := range services {
			s.close()
		}
	}()
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 4096), maxBody)
	out := json.NewEncoder(os.Stdout)
	for scanner.Scan() {
		var q request
		if err := json.Unmarshal(scanner.Bytes(), &q); err != nil {
			out.Encode(map[string]any{"v": version, "ok": false, "error": "invalid control request"})
			continue
		}
		result, err := command(q)
		if err != nil {
			reason := "link operation failed; check configuration and readiness"
			if e, ok := err.(controlError); ok {
				reason = string(e)
			}
			out.Encode(map[string]any{"v": version, "ok": false, "error": reason})
		} else {
			out.Encode(map[string]any{"v": version, "ok": true, "result": result})
		}
		if strings.EqualFold(q.Op, "shutdown") {
			return
		}
	}
}
