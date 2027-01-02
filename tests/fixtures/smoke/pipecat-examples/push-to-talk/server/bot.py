"""Push-to-talk example: its bot is in the server folder, not directly in the example's."""

from pipecat.pipeline import Pipeline
from pipecat.services.openai import OpenAILLMService


def main() -> None:
    Pipeline([OpenAILLMService()])


if __name__ == "__main__":
    main()
