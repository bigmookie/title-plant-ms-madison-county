# Document Reader

Two ways to get text out of documents:

1. **document_reader.py** - OCR a scanned PDF with Google Document AI, then optionally have an AI model fix obvious OCR errors
2. **verbatim_extractor.py** - Extract the text layer of a PDF that already has one, or a text file. No OCR, no AI

## Setup

1. `pip install -r requirements.txt` from the project folder. For OpenAI or Gemini, also install `openai` or `google-genai`
2. Copy `.env.example` to `.env` and set the Document AI values and the key for the AI service you use (`OPENAI_API_KEY`, `GEMINI_API_KEY`, or `CLAUDE_API_KEY`)

## Usage

### document_reader.py

```bash
# Pick the file and AI service interactively
python doc_reader/document_reader.py

# OCR only, no AI
python doc_reader/document_reader.py --file document.pdf --model 4

# OCR, then correct with Claude (1=OpenAI, 2=Google, 3=Claude)
python doc_reader/document_reader.py --file document.pdf --model 3 --output document.txt
```

If the AI correction fails or comes back incomplete, the uncorrected OCR text is saved with a warning and the exit code is 1.

### Verbatim Text Extractor (verbatim_extractor.py)

```bash
# Extract text verbatim from a document
python verbatim_extractor.py --file document.pdf

# Split large documents into chunks (specify chunk size in characters)
python verbatim_extractor.py --file document.pdf --chunk-size 10000

# Specify an output file
python verbatim_extractor.py --file document.pdf --output extracted.txt
```

### Options for document_reader.py

- `--file`: Path to the PDF (default: choose in a dialog)
- `--model`: 1=OpenAI, 2=Google, 3=Claude, 4=None
- `--output`: Output file (default: same name with .txt)

### Options for verbatim_extractor.py

- `--file`: Path to the document (required)
- `--chunk-size`: Size in characters for splitting large documents (0 means no chunking)
- `--output`: Specify the output file path

## License

MIT