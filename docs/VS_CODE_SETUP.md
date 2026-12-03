# VS Code + Continue + Ollama

## 1. Install local runtime
Install Ollama for Windows from its official website. Keep the local API on its default loopback endpoint (`127.0.0.1:11434`).
In PowerShell:
```powershell
ollama pull qwen3.8:27b
ollama pull nomic-embed-text
ollama list
```
Model tags evolve. If the suggested Qwen tag is unavailable, use the current supported Qwen instruct/coder tag listed in the Ollama model library and update `.env` and Continue config to match.

## 2. Install VS Code and Continue
Install Visual Studio Code and the Continue extension from the official VS Code Marketplace.
Copy `vscode/.continue/config.yaml` into your VS Code user Continue config location (or import it through Continue's configuration UI). Check the current Continue docs because config UI and schema can evolve.

## 3. Configure Ensemble Copilot API
Add these values to `.env`:
```env
OLLAMA_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3.8:27b
OLLAMA_TIMEOUT_SECONDS=180
```
Install requirements and start the API:
```powershell
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8787
```
Check:
- `http://127.0.0.1:8787/assistant/status`
- `POST http://127.0.0.1:8787/assistant/chat`
with JSON:
```json
{"question":"Find the indexed C functions related to invoice calculation and explain the evidence."}
```

## 4. Connect Continue to the Ensemble Copilot tools (MCP)
The included Continue config registers a local stdio MCP server (`python -m app.mcp_server`). It exposes only three read-only tools: indexed knowledge search, symbol/resource lookup and heuristic dependency candidates.

Important: Continue launches this process, so start VS Code with the project directory as its working directory, or adjust the MCP command to use the absolute path to the project virtual-environment Python and configure the MCP server's working directory using the current Continue config schema. The Python environment must have the project requirements installed. If Continue cannot launch it, inspect the extension logs and use the full `.venv\\Scripts\\python.exe` path in the MCP command.

## 5. How to use the two interfaces
- Continue is the in-editor assistant for selected code, edits and autocomplete.
- Ensemble Copilot's `/assistant/chat` endpoint is the architecture-aware chat that can search its indexed knowledge base and dependency candidates.
- Continue's Agent mode can now call the local Ensemble Copilot MCP tools. Do not configure arbitrary shell or production tools.

## Safety
This setup is local-only and has no cloud fallback. Continue's model and embedding requests go to the local Ollama API. Avoid enabling telemetry or cloud model providers if your requirement is strict local operation. Do not expose Ollama or the FastAPI service to your network. Only index employer-approved code/docs and sanitized exports.
