package transport

import (
	"net"
	"net/netip"
)

// PeerIdentity binds HTTP admission to Tailcat's authenticated node table.
// The caller must not substitute any request-provided identity header.
func (s *Server) PeerIdentity(remote string) string {
	host, _, err := net.SplitHostPort(remote)
	if err != nil {
		return ""
	}
	ip, err := netip.ParseAddr(host)
	if err != nil {
		return ""
	}
	for k, p := range s.node.Status().Peer {
		for _, a := range p.TailscaleIPs {
			if a == ip {
				return k.String()
			}
		}
	}
	return ""
}

func (s *Server) PathStatus() string {
	status := "unknown"
	for _, p := range s.node.Status().Peer {
		if p.CurAddr != "" {
			return "direct"
		}
		if p.Relay != "" {
			status = "relayed"
		}
	}
	return status
}
