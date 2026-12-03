"""Opt-in SVT resolver descriptors; deliberately excluded from normal publication."""
import re

SVT_PROVIDER = "svt-play"
SVT_URI_PATTERN = re.compile(
    r"^beasted-resolve://svt-play/ch-(svt1|svt2|svt24|barnkanalen|kunskapskanalen)$"
)

# tvg-id values follow the IPTV-Org/Swedish XMLTV convention observed in the
# existing channel catalogue. SVT24 and Barnkanalen share the combined EPG id.
SVT_CHANNELS = (
    {"channel_id": "ch-svt1", "name": "SVT1", "tvg_id": "SVT1.se@HD"},
    {"channel_id": "ch-svt2", "name": "SVT2", "tvg_id": "SVT2.se@HD"},
    {"channel_id": "ch-svt24", "name": "SVT24", "tvg_id": "SVTBarnSVT24.se@HD"},
    {"channel_id": "ch-barnkanalen", "name": "Barnkanalen", "tvg_id": "SVTBarnSVT24.se@HD"},
    {"channel_id": "ch-kunskapskanalen", "name": "Kunskapskanalen", "tvg_id": "Kunskapskanalen.se@HD"},
)


def resolver_uri(channel_id):
    """Return a URI only for one of the explicitly registered SVT channel IDs."""
    candidate = f"beasted-resolve://{SVT_PROVIDER}/{channel_id}"
    if not SVT_URI_PATTERN.fullmatch(candidate):
        raise ValueError("unsupported_svt_resolver_channel")
    return candidate


def validate_resolver_uri(value):
    """Exact allowlist validation; intentionally no wildcard scheme support."""
    return isinstance(value, str) and SVT_URI_PATTERN.fullmatch(value) is not None


def render_svt_m3u():
    """Render a fixture only; normal Teclosync refresh/publication never calls this."""
    lines = ["#EXTM3U"]
    for channel in SVT_CHANNELS:
        uri = resolver_uri(channel["channel_id"])
        lines.append(
            '#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{name}" '
            'group-title="Sweden" x-provider="svt-play" '
            'x-resolver="svt-play" x-channel-id="{channel_id}",{name}'.format(
                **channel
            )
        )
        lines.append(uri)
    return "\n".join(lines) + "\n"
