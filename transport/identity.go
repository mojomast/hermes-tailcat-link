package transport

// PathStatus reports only path evidence exposed by the pinned engine. Absence
// of a peer record is unknown, NOT proof of direct connectivity. Tailcat's
// DERP bootstrap ping is not a data-path probe and must not be substituted.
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
