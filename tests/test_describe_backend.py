"""describe_backend() should label each backend with its model and, where it has one, its URL/region.

Uses settings overrides (not os.environ) so each case is self-contained and independent
of the developer's actual environment — overrides win over env and config file (settings.get).
"""

from pattern_vault.client import describe_backend


def test_describe_backend_anthropic():
    label = describe_backend({"model.backend": "anthropic", "model.model": "claude-opus-5-5"})

    assert "Anthropic" in label
    assert "claude-opus-5-5" in label


def test_describe_backend_bedrock():
    label = describe_backend(
        {
            "model.backend": "bedrock",
            "model.model": "anthropic.claude-sonnet-4-5-20250929-v1:0",
            "bedrock.region": "eu-west-1",
        }
    )

    assert "Bedrock" in label
    assert "eu-west-1" in label
    assert "anthropic.claude-sonnet-4-5-20250929-v1:0" in label


def test_describe_backend_bifrost():
    label = describe_backend(
        {
            "model.backend": "bifrost",
            "model.model": "bedrock/eu.anthropic.claude-haiku-4-5-20251001-v1:0",
            "bifrost.url": "http://localhost:8080/anthropic",
        }
    )

    assert "Bifrost" in label
    assert "http://localhost:8080/anthropic" in label
    assert "bedrock/eu.anthropic.claude-haiku-4-5-20251001-v1:0" in label


def test_describe_backend_ollama():
    label = describe_backend(
        {
            "model.backend": "ollama",
            "model.model": "qwen2.5-coder:7b",
            "ollama.base_url": "http://localhost:11434",
        }
    )

    assert "Ollama" in label
    assert "http://localhost:11434/v1" in label
    assert "qwen2.5-coder:7b" in label
