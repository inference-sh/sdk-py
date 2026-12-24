"""Models package for inference.sh SDK."""

from .base import BaseApp, BaseAppInput, BaseAppOutput, BaseAppSetup, Metadata
from .file import File, untrusted_input
from .socket import Socket
from .stream import Live, PCM16, Stream, Update, media
from .llm import (
    ContextMessageRole,
    Message,
    ContextMessage,
    ChatInput,
    LLMInput,
    LLMOutput,
    LLMDelta,
    ModelSettings,
    ModelSettingsCapabilityMixin,
    build_messages,
    output_token_limit,
    sampling_params,
    SAMPLING_FIELDS,
    stream_generate,
    timing_context,
)
from .decision import (
    DecisionInput,
    DecisionVideoInput,
    DecisionVisionInput,
    DecisionOutput,
)
from .output_meta import (
    MetaItem,
    TextMeta,
    ImageMeta,
    VideoMeta,
    AudioMeta,
    RawMeta,
    OutputMeta,
    probe_video,
)
from inferencesh.output_meta_gen import MetaItemType, VideoResolution
from .errors import (
    APIError,
    RequirementsNotMetError,
    RequirementError,
    SetupAction,
)
from .response import Response

__all__ = [
    "Live",
    "PCM16",
    "Stream",
    "Update",
    "media",
    "Socket",
    "BaseApp",
    "BaseAppInput",
    "BaseAppOutput",
    "BaseAppSetup",
    "File",
    "untrusted_input",
    "Metadata",
    # Decision types
    "DecisionInput",
    "DecisionVideoInput",
    "DecisionVisionInput",
    "DecisionOutput",
    # LLM types
    "ContextMessageRole",
    "Message",
    "ContextMessage",
    "ChatInput",
    "LLMInput",
    "LLMOutput",
    "LLMDelta",
    "ModelSettings",
    "ModelSettingsCapabilityMixin",
    "build_messages",
    "output_token_limit",
    "sampling_params",
    "SAMPLING_FIELDS",
    "stream_generate",
    "timing_context",
    # OutputMeta types
    "MetaItem",
    "MetaItemType",
    "TextMeta",
    "ImageMeta",
    "VideoMeta",
    "VideoResolution",
    "AudioMeta",
    "RawMeta",
    "OutputMeta",
    "probe_video",
    # Error types
    "APIError",
    "RequirementsNotMetError",
    "RequirementError",
    "SetupAction",
    # Response envelope
    "Response",
]
