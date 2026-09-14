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
	// Tailcat v0.6.0 Status() is the engine table, not the Tailscale
	// control-plane table: TailscaleIPs is not populated. Its authenticated
	// WireGuard AllowedIPs are tcAddrForKey (tailcat.go:1675). Mirror that
	// pinned derivation and fail closed if the truncated address is ambiguous.
	// Derivation from Tailcat, Copyright Tailscale Inc., BSD-3-Clause.
	identity := ""
	for k := range s.node.Status().Peer {
		raw := k.Raw32()
		a := [16]byte{0xfd, 0x7a, 0x11, 0x5c, 0xa1, 0xe0}
		copy(a[6:], raw[:10])
		if netip.AddrFrom16(a) == ip {
			if identity != "" {
				return ""
			}
			identity = k.String()
		}
	}
	return identity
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
