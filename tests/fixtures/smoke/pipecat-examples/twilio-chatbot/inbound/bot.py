"""Inbound Twilio call example: no code file sits directly in the example's folder."""

from pipecat.pipeline import Pipeline
from pipecat.services.openai import OpenAILLMService


def main() -> None:
    Pipeline([OpenAILLMService()])


if __name__ == "__main__":
    main()
