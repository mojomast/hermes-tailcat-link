// Package transport exposes a single HTTP service over an explicitly configured
// Tailcat connection. It intentionally has no shell, subnet, UDP or arbitrary-port API.
package transport

import (
	"context"
	"errors"
	"net"
	"net/http"
	"sync"
	"time"

	"github.com/tailscale/tailcat"
	"tailscale.com/tailcfg"
	"tailscale.com/types/key"
	"tailscale.com/wgengine/filter"
)

const servicePort = 9900

// Identity and Addr contain secrets. Callers must never log or format them.
// Startup is explicit; constructing a Config performs no network activity.
type Config struct {
	Key     key.NodePrivate
	PSK     tailcat.PresharedKey
	Region  *tailcfg.DERPRegion
	Clients []key.NodePublic
	// Enrollment allows unpaired keys ONLY for a caller-supplied enrollment handler.
	Enrollment bool
}

type listener struct {
	conns chan net.Conn
	done  chan struct{}
	once  sync.Once
}

type boundedConn struct {
	net.Conn
	once    sync.Once
	release func()
}

func (c *boundedConn) Close() error {
	err := c.Conn.Close()
	c.once.Do(c.release)
	return err
}

func (l *listener) Accept() (net.Conn, error) {
	select {
	case <-l.done:
		return nil, net.ErrClosed
	case c := <-l.conns:
		return c, nil
	}
}
func (l *listener) Close() error   { l.once.Do(func() { close(l.done) }); return nil }
func (l *listener) Addr() net.Addr { return &net.TCPAddr{Port: servicePort} }

// Server owns the Tailcat engine and HTTP connections. Close revokes transport
// access, including already accepted connections; it does not cancel agent work.
type Server struct {
	node     *tailcat.Server
	http     *http.Server
	listener *listener
}

func Start(cfg Config, handler http.Handler) (*Server, error) {
	if cfg.Key.IsZero() || cfg.PSK.IsZero() || cfg.Region == nil || (len(cfg.Clients) == 0 && !cfg.Enrollment) || handler == nil {
		return nil, errors.New("link: explicit identity, relay region, allowed client and handler required")
	}
	l := &listener{conns: make(chan net.Conn), done: make(chan struct{})}
	slots := make(chan struct{}, 16)
	node := &tailcat.Server{Key: cfg.Key, PresharedKey: cfg.PSK, Region: cfg.Region,
		AllowedClients: append([]key.NodePublic(nil), cfg.Clients...),
		Logf:           func(string, ...any) {},
		ServedTCPPorts: []filter.PortRange{{First: servicePort, Last: servicePort}},
	}
	node.OnTCP = func(port uint16) func(net.Conn) {
		if port != servicePort {
			return nil
		}
		return func(c net.Conn) {
			select {
			case slots <- struct{}{}:
			default:
				c.Close()
				return
			}
			c = &boundedConn{Conn: c, release: func() { <-slots }}
			// Do not accumulate goroutines or queues when HTTP cannot accept.
			select {
			case <-l.done:
				c.Close()
			case l.conns <- c:
			default:
				c.Close()
			}
		}
	}
	limited := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if cfg.Enrollment && (r.Method != "POST" || (r.URL.Path != "/enroll" && r.URL.Path != "/ack")) {
			http.NotFound(w, r)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
		handler.ServeHTTP(w, r)
	})
	s := &Server{node: node, listener: l, http: &http.Server{Handler: limited,
		ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 30 * time.Second,
		WriteTimeout: 2 * time.Minute, IdleTimeout: 15 * time.Second, MaxHeaderBytes: 16 << 10}}
	if err := node.Start(); err != nil {
		node.Close()
		l.Close()
		return nil, errors.New("link: transport startup failed")
	}
	go s.http.Serve(l)
	return s, nil
}

// Address is secret control-plane material, never ordinary status data.
func (s *Server) Address() tailcat.Addr { return s.node.TailcatAddr() }
func (s *Server) Close() error          { s.listener.Close(); s.http.Close(); return s.node.Close() }

// Client uses only the pinned Tailcat server and fixed service port. Neither
// Agent Card URLs nor redirects can change the actual transport destination.
type Client struct {
	node *tailcat.Client
	http *http.Client
	tr   *http.Transport
}

func NewClient(address tailcat.Addr, identity key.NodePrivate) (*Client, error) {
	if identity.IsZero() {
		return nil, errors.New("link: persistent client identity required")
	}
	if _, err := tailcat.ParseAddr(address); err != nil {
		return nil, errors.New("link: invalid peer address; re-pair explicitly")
	}
	node := &tailcat.Client{Server: address, Key: identity, Logf: func(string, ...any) {}}
	tr := &http.Transport{Proxy: nil, MaxConnsPerHost: 4, MaxIdleConns: 4, IdleConnTimeout: 15 * time.Second,
		ResponseHeaderTimeout: 30 * time.Second, MaxResponseHeaderBytes: 16 << 10,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			return node.DialTCPPort(ctx, servicePort)
		}}
	return &Client{node: node, tr: tr, http: &http.Client{Transport: tr, Timeout: 2 * time.Minute,
		CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("link: redirect refused") }}}, nil
}
func (c *Client) Do(req *http.Request) (*http.Response, error) {
	if req.URL.Scheme != "http" || req.URL.Host != "peer.invalid" || req.URL.User != nil {
		return nil, errors.New("link: only the pinned logical peer endpoint is permitted")
	}
	return c.http.Do(req)
}
func (c *Client) Close() error { c.tr.CloseIdleConnections(); return c.node.Close() }
