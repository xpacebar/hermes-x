# Third-Party Software Notices

HERMES X depends on or interfaces with several open-source software libraries.
This document outlines major components and their respective licenses.

## 1. Upstream Hermes Agent
- Origin: Nous Research
- License: MIT License
- Repository: https://github.com/NousResearch/Hermes-Agent

## 2. Python Dependencies
- **PyYAML** (MIT License) - YAML configuration parsing
- **pydantic** (MIT License) - Data validation and schema enforcement
- **aiohttp** (Apache 2.0 License) - Asynchronous HTTP client/server
- **httpx** (BSD-3-Clause License) - HTTP client
- **requests** (Apache 2.0 License) - HTTP requests library
- **urllib3** (MIT License) - HTTP connection pooling
- **python-dotenv** (BSD-3-Clause License) - Environment variable loading
- **openai** (Apache 2.0 License) - OpenAI-compatible SDK
- **anthropic** (MIT License) - Anthropic SDK
- **python-telegram-bot** (LGPLv3 License) - Telegram messaging interface
- **fastapi** (MIT License) - HTTP and WebSocket API server
- **uvicorn** (BSD-3-Clause License) - ASGI server
- **rich** (MIT License) - Terminal formatting and CLI UI
- **click** (BSD-3-Clause License) - CLI command parsing
- **playwright** (Apache 2.0 License, optional/dev) - Browser automation
- **pytest** (MIT License, dev) - Automated test runner

## 3. Security Scanning Utilities
- **Tirith Security Scanner**: Optional supply-chain security utility. When enabled, binaries or Python packages are fetched in accordance with user policies and upstream instructions.
