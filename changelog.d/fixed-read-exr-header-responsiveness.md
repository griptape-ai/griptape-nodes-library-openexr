- Read EXR and canvas previews read EXR headers in a separate process. A slow header read no
  longer holds the engine's Python GIL, and changing the selection cancels superseded reads.
