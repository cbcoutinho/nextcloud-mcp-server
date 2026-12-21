"""Provider registry and factory for auto-detection and instantiation."""

import logging

import httpx2
from nextcloud_client.log_safety import sanitize_url

from ..config import get_settings
from .base import Provider
from .bedrock import BedrockProvider
from .mistral import MistralProvider
from .ollama import OllamaProvider
from .openai import OpenAIProvider
from .simple import SimpleProvider

logger = logging.getLogger(__name__)


def create_provider() -> Provider:
    """
    Auto-detect and create provider based on configured settings.

    Settings are sourced via :func:`nextcloud_mcp_server.config.get_settings`,
    which reads from settings files and environment variables (env vars
    always win, see ADR-024/025).

    Priority order:

    1. Bedrock - if ``aws_region`` or ``bedrock_embedding_model`` is set
    2. OpenAI - if ``openai_api_key`` is set
    3. Mistral - if ``mistral_api_key`` is set
    4. Ollama - if ``ollama_base_url`` is set
    5. Simple - fallback for testing/development

    Returns:
        Provider instance
    """
    settings = get_settings()

    # 0. Gateway (manual-only; never autodetected). When
    #    EMBEDDING_PROVIDER=gateway, bypass the autodetect chain entirely
    #    and route embeddings through the Astrolabe Cloud embedding gateway
    #    (design §10.1/§10.2). Lazy import to avoid an import cycle
    #    (providers/gateway → providers/openai → ... → registry).
    if settings.embedding_provider == "gateway":
        from .gateway import (  # noqa: PLC0415
            GatewayProvider,
            build_gateway_token_provider,
        )

        # Settings.__post_init__ guarantees the URL is set when the
        # provider is gateway; assert narrows the type for the checker.
        assert settings.embedding_gateway_url is not None
        token_provider = build_gateway_token_provider(settings)
        logger.info(
            "Using embedding gateway provider: url=%s, model=%s, auth=%s",
            sanitize_url(settings.embedding_gateway_url),
            settings.embedding_gateway_model,
            token_provider.auth_label if token_provider else "none",
        )
        return GatewayProvider(
            base_url=settings.embedding_gateway_url,
            embedding_model=settings.embedding_gateway_model,
            token_provider=token_provider,
            embedding_dimensions=settings.embedding_dimensions,
            image_embedding_model=settings.image_embedding_model,
            image_embedding_dimensions=settings.image_embedding_dimensions,
        )

    # 1. Bedrock
    if settings.aws_region or settings.bedrock_embedding_model:
        logger.info(
            "Using Bedrock provider: region=%s, embedding_model=%s",
            settings.aws_region,
            settings.bedrock_embedding_model,
        )
        return BedrockProvider(
            region_name=settings.aws_region,
            embedding_model=settings.bedrock_embedding_model,
            aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
            image_embedding_model=settings.image_embedding_model,
            image_embedding_dimensions=settings.image_embedding_dimensions,
        )

    # 2. OpenAI
    if settings.openai_api_key:
        _warn_image_model_unsupported(settings.image_embedding_model, "OpenAI")
        logger.info(
            "Using OpenAI provider: base_url=%s, embedding_model=%s",
            sanitize_url(settings.openai_base_url or "default"),
            settings.openai_embedding_model,
        )
        return OpenAIProvider(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            embedding_model=settings.openai_embedding_model,
            embedding_dimensions=settings.embedding_dimensions,
        )

    # 3. Mistral
    if settings.mistral_api_key:
        _warn_image_model_unsupported(settings.image_embedding_model, "Mistral")
        logger.info(
            "Using Mistral provider: base_url=%s, embedding_model=%s",
            sanitize_url(settings.mistral_base_url or "default"),
            settings.mistral_embedding_model,
        )
        return MistralProvider(
            api_key=settings.mistral_api_key,
            base_url=settings.mistral_base_url,
            embedding_model=settings.mistral_embedding_model,
        )

    # 4. Ollama
    if settings.ollama_base_url:
        _warn_image_model_unsupported(settings.image_embedding_model, "Ollama")
        logger.info(
            "Using Ollama provider: %s, embedding_model=%s",
            sanitize_url(settings.ollama_base_url),
            settings.ollama_embedding_model,
        )
        return OllamaProvider(
            base_url=settings.ollama_base_url,
            embedding_model=settings.ollama_embedding_model,
            verify_ssl=settings.ollama_verify_ssl,
            embedding_dimensions=settings.embedding_dimensions,
            max_batch_chars=settings.ollama_embed_max_batch_chars,
            timeout=httpx2.Timeout(settings.ollama_embed_timeout, connect=5),
        )

    # 5. Simple (fallback)
    logger.warning(
        "No provider configured (AWS_REGION, OPENAI_API_KEY, "
        "MISTRAL_API_KEY, OLLAMA_BASE_URL not set). "
        "Using SimpleProvider for testing/development. "
        "For production, configure Bedrock, OpenAI, Mistral, or Ollama."
    )
    return SimpleProvider(
        dimension=settings.simple_embedding_dimension,
        image_embedding_model=settings.image_embedding_model,
    )


def _warn_image_model_unsupported(image_model: str | None, provider: str) -> None:
    """Say so when IMAGE_EMBEDDING_MODEL is set on a provider without image support.

    The capability stays off either way (ADR-042 §8); the warning keeps a
    configured-but-ignored model from reading as a silently broken feature.
    """
    if image_model:
        logger.warning(
            "IMAGE_EMBEDDING_MODEL=%s is set, but the %s provider has no image "
            "embedding support; image embeddings stay off. Route images through "
            "the embedding gateway (EMBEDDING_PROVIDER=gateway) or Bedrock.",
            image_model,
            provider,
        )


# Singleton instance
_provider: Provider | None = None


def get_provider() -> Provider:
    """
    Get singleton provider instance.

    Returns:
        Global Provider instance (auto-detected on first call)
    """
    global _provider
    if _provider is None:
        _provider = create_provider()
    return _provider


def reset_provider():
    """
    Reset singleton provider instance.

    Useful for testing or reconfiguration.
    """
    global _provider
    _provider = None
