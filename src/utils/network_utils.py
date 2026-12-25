"""Numeric public-unicast validation shared by controlled outbound transports."""
import ipaddress

_IPV4_TRANSITION_RELAY = ipaddress.ip_network("192.88.99.0/24")


def public_unicast_address(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or "%" in value:
        raise ValueError("A numeric public unicast address is required")
    address = ipaddress.ip_address(value)
    if (not address.is_global or address.is_multicast or address.is_reserved or address.is_unspecified
            or address.is_loopback or address.is_link_local
            # IANA deprecated 6to4 relay space; the more-specific 6a44 relay is not globally reachable.
            or address.version == 4 and address in _IPV4_TRANSITION_RELAY
            or address.version == 6 and (address.is_site_local or address.ipv4_mapped is not None
                                        or address.sixtofour is not None or address.teredo is not None)):
        raise ValueError("A numeric public unicast address is required")
    return address
