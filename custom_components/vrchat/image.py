"""Setup images for the VRChat integration."""

from datetime import UTC, datetime

from homeassistant.components.image import ImageEntity, ImageEntityDescription
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)

from .coordinator import (
    VRChatConfigEntry,
    VRChatUserDataEntity,
    VRChatUserLocationEntityMixin,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VRChatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up entry."""
    await config_entry.runtime_data.async_setup_platform(
        Platform.IMAGE, async_get_current_platform()
    )


class VRChatUserDataImageEntity(
    VRChatUserDataEntity, ImageEntity, platform=Platform.IMAGE
):
    """Base entity for all VRChat images."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, user):
        """Initialize both parents."""
        super().__init__(user)
        ImageEntity.__init__(self, self.user.account.hass)

    @property
    def image_url(self):
        """The state."""
        return self.vrchat_user_data_state

    @property
    def image_last_updated(self):
        """The actual home assistant state."""
        self._update_image_url()
        return self._attr_image_last_updated

    def _update_image_url(self) -> None:
        """Invalidate cached bytes when the source URL changes."""
        current_image_url = self.image_url
        if self._attr_image_url != current_image_url:
            self._attr_image_url = current_image_url
            self._attr_image_last_updated = (
                datetime.now(UTC) if current_image_url is not None else None
            )
            self._cached_image = None

    async def async_image(self) -> bytes | None:
        """Refresh the URL before serving a cached image."""
        self._update_image_url()
        return await super().async_image()

    @property
    def extra_state_attributes(self):
        """Show image URL."""
        return {"image_url": self.image_url}


class VRChatUserLocationImage(VRChatUserLocationEntityMixin, VRChatUserDataImageEntity):
    """VRChat user location image entity."""

    entity_description = ImageEntityDescription(
        key="locationImage", icon="mdi:image-marker"
    )

    @property
    def vrchat_user_data_state(self):
        """Location image url."""
        if self.explicit_hidden_location is not None:
            return None
        return self.vrchat_user_world_data_get("imageUrl")

    @property
    def entity_picture(self):
        """Location image thumbnail URL."""
        if self.explicit_hidden_location is not None:
            return None
        return self.vrchat_user_world_data_get("thumbnailImageUrl")


class VRChatUserCurrentAvatarImage(VRChatUserDataImageEntity):
    """VRChat user current avatar image entity."""

    entity_description = ImageEntityDescription(
        key="currentAvatarImage", icon="mdi:account-box"
    )

    @classmethod
    def get_state_from_user_data(cls, user_data, key=None):
        """Current avatar image URL."""
        if key is None:
            key = "currentAvatarImageUrl"
        return super().get_state_from_user_data(user_data, key)

    @property
    def entity_picture(self):
        """Current avatar image thumbnail URL."""
        return self.get_state_from_user_data(
            self.user.data, "currentAvatarThumbnailImageUrl"
        ) or self.get_state_from_user_data(self.user.data, "currentAvatarImageUrl")
