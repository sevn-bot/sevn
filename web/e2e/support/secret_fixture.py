"""Start the real sevn CLI with a scripted, credential-free model."""

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from sevn.__main__ import main
from sevn.runtime.models import use_model
from sevn.runtime.tool_names import provider_name

# The model sees provider-safe tool names (D12); sevn keeps the dotted one.
SECRET_TOOL = {"secret.request", provider_name("secret.request")}


def respond(messages, _info):
    if any(
        isinstance(part, ToolReturnPart) and part.tool_name in SECRET_TOOL
        for message in messages
        for part in message.parts
    ):
        return ModelResponse(parts=[TextPart("Fixture key saved")])
    return ModelResponse(
        parts=[
            ToolCallPart(
                "secret.request",
                {
                    "name": "demo-key",
                    "label": "Demo key",
                    "kind": "api_key",
                    "scope": "host",
                },
                "call_secret_fixture",
            )
        ]
    )


if __name__ == "__main__":
    use_model(FunctionModel(respond))
    main()
