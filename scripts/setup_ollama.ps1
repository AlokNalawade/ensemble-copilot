# Run after installing Ollama for Windows.
# Model tags can change; confirm the exact tag in the Ollama library before pulling.
$ErrorActionPreference = "Stop"
ollama pull qwen3.8:27b
ollama pull nomic-embed-text
Write-Host "Models pulled. Start the Ensemble Copilot API in a separate terminal."
