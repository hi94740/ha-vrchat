"""Project VRChat profiles onto the fields exposed to Home Assistant."""

from collections.abc import Mapping

# A deliberate subset of Get User profile fields, not the SDK's User model:
# that model also contains viewer-specific notes, friend keys and locations.
_PUBLIC_PROFILE_FIELDS = (
    "id",
    "displayName",
    "status",
    "statusDescription",
    "state",
    "bio",
    "pronouns",
    "iconUrl",
    "userIcon",
    "profilePicOverride",
    "currentAvatarImageUrl",
    "currentAvatarThumbnailImageUrl",
    "bannerUrl",
    "date_joined",
    "imageUrl",
)


def public_profile(data: Mapping[str, object]) -> dict[str, str]:
    """Return an independent profile snapshot, excluding nested and private data."""
    result: dict[str, str] = {}
    for key in _PUBLIC_PROFILE_FIELDS:
        if isinstance(value := data.get(key), str):
            result[key] = value
    return result


def public_event_content(event_type: str, content: object) -> object:
    """Keep the Pipeline envelope, limiting known user profile payloads."""
    is_profile_event = event_type.startswith("friend-") or event_type == "user-update"
    if not isinstance(content, dict):
        return None if is_profile_event else content

    if is_profile_event:
        result: dict = public_profile(content)
        # Routing and location metadata intentionally sent with friend events are
        # distinct from the account's own raw profile fields.
        keys = ("userId",)
        if event_type.startswith("friend-"):
            keys += (
                "location",
                "instanceId",
                "worldId",
                "travelingToLocation",
                "travelingToInstance",
                "travelingToWorld",
                "travelingToWorldId",
                "platform",
            )
        for key in keys:
            if isinstance(value := content.get(key), str):
                result[key] = value
        if event_type.startswith("friend-") and isinstance(
            world := content.get("world"), dict
        ):
            result["world"] = world
    else:
        result = content.copy()

    if "user" in content:
        user = content["user"]
        result["user"] = public_profile(user) if isinstance(user, dict) else None
    return result
