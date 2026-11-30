from superlight.window_providers.base import WindowProvider
from superlight.window_providers.x11 import X11Provider


# In order of preference. Wayland providers can be added here when they exist, and the Apps page falls back to
# grouping processes when none of them is available.
PROVIDERS = (X11Provider,)


def current_provider():
    """Returns the first provider that can read windows in this session, or None."""
    for provider_class in PROVIDERS:
        provider = provider_class()
        try:
            if provider.is_available():
                return provider
        except Exception:
            continue
    return None
