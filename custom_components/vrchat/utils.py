"""Utils for the VRChat integration."""

import base64


def svg_file_uri(svg: str):
    """Turn svg string into file uri."""
    return f"data:image/svg+xml;charset=utf-8;base64,{base64.b64encode(svg.encode()).decode('ascii')}"
