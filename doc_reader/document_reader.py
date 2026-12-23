import os
import sys
import argparse
from pathlib import Path
from typing import Optional, List
import datetime
import uuid

from dotenv import load_dotenv

# Cloud and AI libraries are imported where they are used, so only the services
# you actually use need to be installed.

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def get_api_key(name: str) -> Optional[str]:
    """Read an API key from the environment, ignoring .env.example placeholders."""
    key = os.getenv(name, "").strip()
    return None if not key or key.startswith(("your-", "insert-")) else key


# --- Configuration ---
# Google Document AI settings
PROJECT_ID = os.getenv("DOCUMENT_AI_PROJECT_ID", "deed-reader")
LOCATION = os.getenv("DOCUMENT_AI_LOCATION", "us")
PROCESSOR_ID = os.getenv("DOCUMENT_AI_PROCESSOR_ID", "2a9f06e7330cbb0a")

# Google Cloud Storage settings for batch processing
GCS_BUCKET_NAME = os.getenv("DOCUMENT_AI_BUCKET", "deed-reader-bucket")
GCS_UPLOAD_PREFIX = "deed-reader-pdf-uploads"
GCS_OUTPUT_PREFIX = "deed-reader-batch-output"

# API keys for services
OPENAI_API_KEY = get_api_key("OPENAI_API_KEY")
GEMINI_API_KEY = get_api_key("GEMINI_API_KEY")
CLAUDE_API_KEY = get_api_key("CLAUDE_API_KEY") or get_api_key("ANTHROPIC_API_KEY")

# Model configurations
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
OPENAI_MAX_TOKENS = 16384

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-pro")
GEMINI_MAX_TOKENS = 32768

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-6")
CLAUDE_MAX_TOKENS = 64000

# Estimated tokens of document text per request. The reply repeats the text, so
# this stays well under the output limits above.
CHUNK_TOKENS = {"openai": 8000, "gemini": 8000, "claude": 12000}

DEFAULT_AI_SERVICE = None
DOCUMENT_AI_CLIENT = None


class AIServiceError(Exception):
    """The AI service failed or returned an incomplete answer."""


# --- Document AI Functions ---
def get_document_ai_client():
    """Initialize and return the Document AI client."""
    from google.api_core.client_options import ClientOptions
    from google.cloud import documentai

    global DOCUMENT_AI_CLIENT
    
    if DOCUMENT_AI_CLIENT is None:
        opts = ClientOptions(api_endpoint=f"{LOCATION}-documentai.googleapis.com")
        DOCUMENT_AI_CLIENT = documentai.DocumentProcessorServiceClient(client_options=opts)
    
    return DOCUMENT_AI_CLIENT

def get_pdf_page_count(pdf_path: str) -> int:
    """Return the number of pages in a PDF file."""
    import pypdf

    with open(pdf_path, "rb") as f:
        reader = pypdf.PdfReader(f)
        return len(reader.pages)

def generate_job_id(filename: str) -> str:
    """Generate a unique job ID based on timestamp and filename."""
    date_prefix = datetime.datetime.now().strftime("%Y%m%d")
    base_name = Path(filename).stem
    short_uuid = str(uuid.uuid4())[:8]
    return f"{date_prefix}_{base_name}_{short_uuid}"

def upload_to_gcs(local_file_path: str, bucket_name: str, prefix: str, job_id: str) -> str:
    """Upload a file to Google Cloud Storage."""
    from google.cloud import storage

    client = storage.Client()
    bucket = client.bucket(bucket_name)
    job_prefix = f"{prefix}/{job_id}"
    blob = bucket.blob(f"{job_prefix}/{Path(local_file_path).name}")
    blob.upload_from_filename(local_file_path)
    return f"gs://{bucket_name}/{blob.name}"

def batch_process_documents(
    project_id: str,
    location: str,
    processor_id: str,
    gcs_output_uri: str,
    gcs_input_uri: str,
    input_mime_type: str = "application/pdf",
):
    """Batch-process documents using Document AI."""
    from google.cloud import documentai

    client = get_document_ai_client()
    name = client.processor_path(project_id, location, processor_id)
    
    # Configure Input(s)
    input_docs = documentai.GcsDocuments(documents=[
        documentai.GcsDocument(
            gcs_uri=gcs_input_uri,
            mime_type=input_mime_type
        )
    ])
    input_config = documentai.BatchDocumentsInputConfig(gcs_documents=input_docs)
    
    # Configure Output
    output_config = documentai.DocumentOutputConfig(
        gcs_output_config=documentai.DocumentOutputConfig.GcsOutputConfig(
            gcs_uri=gcs_output_uri
        )
    )
    
    # Build the BatchProcessRequest
    request = documentai.BatchProcessRequest(
        name=name,
        input_documents=input_config,
        document_output_config=output_config,
    )
    
    print("Starting batch processing...")
    operation = client.batch_process_documents(request=request)
    print("Waiting for the operation to complete (this may take a while)...")
    operation.result()  # This blocks until finished
    print("Batch processing complete.")

def shard_number(name: str) -> int:
    """Number at the end of a Document AI output file name (report-10.json -> 10)."""
    suffix = Path(name).stem.rsplit("-", 1)[-1]
    return int(suffix) if suffix.isdigit() else 0

def get_batch_documents_from_gcs(bucket_name: str, prefix: str, job_id: str) -> list:
    """Retrieve processed documents from GCS after batch processing, in page order."""
    from google.cloud import documentai, storage

    storage_client = storage.Client()
    bucket = storage_client.bucket(bucket_name)
    job_prefix = f"{prefix}/{job_id}"
    docs = []
    
    print(f"Looking for documents under: gs://{bucket_name}/{job_prefix}")
    
    # Shards are named ...-0.json to ...-10.json, so sort by number, not by name
    for blob in sorted(bucket.list_blobs(prefix=job_prefix), key=lambda b: shard_number(b.name)):
        if blob.content_type == "application/json":
            content = blob.download_as_bytes()
            document = documentai.Document.from_json(
                content,
                ignore_unknown_fields=True
            )
            docs.append(document)
    
    return docs

def extract_text_with_document_ai(file_path: str) -> str:
    """
    Extract text from a PDF using Google Document AI.
    Uses synchronous processing for small files and batch processing for large ones.
    """
    from google.cloud import documentai

    print(f"Analyzing PDF: {Path(file_path).name}")
    num_pages = get_pdf_page_count(file_path)
    print(f"PDF has {num_pages} page(s)")
    
    # For small documents (≤15 pages), use synchronous processing
    if num_pages <= 15:
        print("Using synchronous processing...")
        client = get_document_ai_client()
        name = client.processor_path(PROJECT_ID, LOCATION, PROCESSOR_ID)
        
        with open(file_path, "rb") as f:
            content = f.read()
        
        raw_document = documentai.RawDocument(content=content, mime_type="application/pdf")
        request = documentai.ProcessRequest(name=name, raw_document=raw_document)
        result = client.process_document(request=request)
        return result.document.text
    
    # For larger documents, use batch processing with GCS
    else:
        print("Using batch processing for large document...")
        job_id = generate_job_id(file_path)
        
        # Upload to GCS
        gcs_input_uri = upload_to_gcs(file_path, GCS_BUCKET_NAME, GCS_UPLOAD_PREFIX, job_id)
        gcs_output_uri = f"gs://{GCS_BUCKET_NAME}/{GCS_OUTPUT_PREFIX}/{job_id}/"
        
        print(f"Uploaded to: {gcs_input_uri}")
        print(f"Results will be stored at: {gcs_output_uri}")
        
        # Process with Document AI
        batch_process_documents(
            PROJECT_ID,
            LOCATION,
            PROCESSOR_ID,
            gcs_output_uri,
            gcs_input_uri
        )
        
        # Retrieve and combine results
        documents = get_batch_documents_from_gcs(GCS_BUCKET_NAME, GCS_OUTPUT_PREFIX, job_id)
        if documents:
            print(f"Retrieved {len(documents)} document(s) from batch processing")
            return "\n".join(doc.text for doc in documents)
        else:
            raise Exception("No documents found after batch processing")

# --- AI Service Functions ---
def initialize_ai_service(choice: Optional[str] = None) -> str:
    """
    Initialize the selected AI service.
    If choice is not provided, prompt the user to select.
    
    Returns:
        The selected service name
    """
    global DEFAULT_AI_SERVICE

    if choice is None:
        print("\nWhich AI service would you like to use for text processing?")
        print(f"[1] OpenAI ({OPENAI_MODEL})")
        print(f"[2] Google ({GEMINI_MODEL})")
        print(f"[3] Anthropic ({CLAUDE_MODEL})")
        print(f"[4] None (Save raw extracted text only)")
        
        while True:
            choice = input("Enter your choice (1, 2, 3, or 4): ").strip()
            if choice in ["1", "2", "3", "4"]:
                break
            print("Invalid choice. Please enter 1, 2, 3, or 4.")
    
    # Fail before paying for OCR rather than after
    missing = {"1": ("OPENAI_API_KEY", OPENAI_API_KEY), "2": ("GEMINI_API_KEY", GEMINI_API_KEY)}.get(choice)
    if missing and not missing[1]:
        raise ValueError(f"{missing[0]} is not set. Add it to .env or the environment.")

    if choice == "1":
        DEFAULT_AI_SERVICE = "openai"
        print(f"Using OpenAI {OPENAI_MODEL}")
    elif choice == "2":
        DEFAULT_AI_SERVICE = "gemini"
        print(f"Using Google {GEMINI_MODEL}")
    elif choice == "3":
        DEFAULT_AI_SERVICE = "claude"
        print(f"Using Anthropic {CLAUDE_MODEL}")
    elif choice == "4":
        DEFAULT_AI_SERVICE = "none"
        print("Skipping AI processing. Raw extracted text will be saved.")
    else:
        raise ValueError("Invalid choice. Must be '1', '2', '3', or '4'.")
    
    return DEFAULT_AI_SERVICE

def gpt_completion(prompt: str, system_prompt: str) -> str:
    """Get completion from OpenAI."""
    from openai import OpenAI

    response = OpenAI(api_key=OPENAI_API_KEY).chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        max_completion_tokens=OPENAI_MAX_TOKENS,
    )
    choice = response.choices[0]
    if choice.finish_reason != "stop":
        raise AIServiceError(f"OpenAI stopped early: {choice.finish_reason}")
    return choice.message.content

def gemini_completion(prompt: str, system_prompt: str) -> str:
    """Get completion from Google Gemini."""
    from google import genai
    from google.genai import types

    response = genai.Client(api_key=GEMINI_API_KEY).models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=GEMINI_MAX_TOKENS,
            system_instruction=system_prompt,
        ),
    )
    if not response.candidates:
        raise AIServiceError("Gemini returned no answer (it may have been blocked)")
    reason = response.candidates[0].finish_reason
    if reason != types.FinishReason.STOP:
        raise AIServiceError(f"Gemini stopped early: {reason}")
    return response.text

def claude_completion(prompt: str, system_prompt: str) -> str:
    """Get completion from Anthropic Claude."""
    import anthropic

    # Without a key the client looks for other Anthropic credentials itself
    client = anthropic.Anthropic(api_key=CLAUDE_API_KEY) if CLAUDE_API_KEY else anthropic.Anthropic()
    with client.messages.stream(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=system_prompt,
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        response = stream.get_final_message()

    if response.stop_reason != "end_turn":
        raise AIServiceError(f"Claude stopped early: {response.stop_reason}")
    return "".join(block.text for block in response.content if block.type == "text")

def ai_completion(prompt: str, system_prompt: str) -> str:
    """
    Get completion from the selected AI service.

    Raises:
        AIServiceError: If the service failed or its answer is incomplete. Errors
            are never returned as text, so they can't end up in a saved document.
    """
    services = {"openai": gpt_completion, "gemini": gemini_completion, "claude": claude_completion}
    if DEFAULT_AI_SERVICE not in services:
        raise ValueError(f"Unknown AI service: {DEFAULT_AI_SERVICE}")

    try:
        text = services[DEFAULT_AI_SERVICE](prompt, system_prompt)
    except AIServiceError:
        raise
    except Exception as e:
        raise AIServiceError(f"{DEFAULT_AI_SERVICE} request failed: {e}") from e

    if not text or not text.strip():
        raise AIServiceError(f"{DEFAULT_AI_SERVICE} returned no text")
    return text

def chunk_text(text: str, chunk_size: int = 6000) -> List[str]:
    """
    Split text into chunks of about chunk_size tokens, at paragraph or sentence
    boundaries where possible. Joining the chunks gives back the original text.
    """
    # For token estimation, we use characters with an average ratio
    # This is approximate: 1 token ≈ 4 characters for English text
    char_size = chunk_size * 4
    
    # Simple chunking by characters with boundary detection
    chunks = []
    start = 0
    
    while start < len(text):
        end = min(start + char_size, len(text))
        
        # Try to end at a paragraph or sentence boundary
        if end < len(text):
            # Look for paragraph break first (higher priority)
            para_break = text.rfind('\n\n', start, end)
            if para_break != -1 and para_break > start + (char_size // 2):
                end = para_break + 2
            else:
                # Try to find sentence endings
                best_break = -1
                for punct in ['.', '!', '?']:
                    for suffix in [' ', '\n']:
                        pos = text.rfind(punct + suffix, start, end)
                        if pos != -1 and pos > best_break:
                            best_break = pos
                
                if best_break != -1 and best_break > start + (char_size // 2):
                    end = best_break + 1
        
        chunks.append(text[start:end])
        start = end
    
    return chunks

def process_with_ai(document_text: str) -> str:
    """
    Process document text with AI to correct OCR errors.
    Handles both short and long documents by chunking if needed.
    """
    if DEFAULT_AI_SERVICE in (None, "none"):
        return document_text

    chunks = chunk_text(document_text, chunk_size=CHUNK_TOKENS[DEFAULT_AI_SERVICE])
    corrected = []
    for i, chunk in enumerate(chunks, 1):
        print(f"Correcting part {i} of {len(chunks)}...")
        body = chunk.strip()
        if not body:
            corrected.append(chunk)
            continue
        # Models trim surrounding whitespace, so put back what separated the parts
        start = chunk.index(body)
        corrected.append(chunk[:start] + correct_ocr_with_ai(body).strip() + chunk[start + len(body):])

    return "".join(corrected)

def correct_ocr_with_ai(text: str) -> str:
    """
    Process extracted text with AI to correct OCR errors.
    """
    system_prompt = (
        "You correct OCR errors in recorded Mississippi land documents (deeds, deeds of trust, "
        "liens). The text will be used for title work, so an unnoticed wrong value is worse than "
        "a visible OCR error. Fix characters the OCR clearly misread. Keep the original wording, "
        "spelling of names, punctuation and layout, including mistakes made by the drafter. Where "
        "a name, date, amount, book/page number, or any part of a legal description is unclear, "
        "leave the OCR text as it is instead of guessing. Reply with the corrected text only."
    )
    prompt = f"<document>\n{text}\n</document>"

    return ai_completion(prompt, system_prompt)

# --- File Selection ---
def select_file() -> Optional[str]:
    """Open a file dialog to select a PDF document."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()  # Hide the main window
    
    file_path = filedialog.askopenfilename(
        title="Select PDF Document",
        filetypes=[
            ("PDF files", "*.pdf"),
            ("All files", "*.*")
        ]
    )
    
    if not file_path:
        print("No file selected.")
        return None
    
    return file_path

# --- Main Function ---
def main():
    """Main entry point for the PDF to text converter."""
    parser = argparse.ArgumentParser(description="Extract text from PDF using Google Document AI and optionally process with AI")
    parser.add_argument("--file", help="Path to the PDF document")
    parser.add_argument("--model", choices=["1", "2", "3", "4"],
                        help="AI service: 1=OpenAI, 2=Google, 3=Claude, 4=None (raw extraction)")
    parser.add_argument("--output", help="Output file path (default: same name as input with .txt extension)")

    args = parser.parse_args()

    # Get file path
    file_path = args.file
    if not file_path:
        file_path = select_file()
        if not file_path:
            return 1  # Exit if no file selected

    # Initialize AI service
    try:
        initialize_ai_service(args.model)
    except ValueError as e:
        print(f"Error initializing AI service: {e}")
        return 1

    # Process the PDF
    try:
        # Extract text using Document AI
        document_text = extract_text_with_document_ai(file_path)
        print(f"Text extraction complete: {len(document_text)} characters")

        # Process with AI if selected
        print("Processing extracted text (using AI if selected)...")
        correction_error = None
        try:
            processed_text = process_with_ai(document_text)
        except AIServiceError as e:
            # Keep the OCR text, which has already been paid for
            correction_error = e
            processed_text = document_text

        # Determine output path
        if args.output:
            output_path = args.output
        else:
            # Save in same folder as input with .txt extension
            path_obj = Path(file_path)
            output_path = str(path_obj.with_suffix('.txt'))

        # Save the text
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(processed_text)

        print(f"Text saved to: {output_path}")
        if correction_error:
            print(f"WARNING: AI correction failed, so this is the uncorrected OCR text: {correction_error}")

        # Print preview
        preview_length = min(500, len(processed_text))
        print("\nResult preview:")
        print(processed_text[:preview_length] + ("..." if len(processed_text) > preview_length else ""))
        return 1 if correction_error else 0

    except Exception as e:
        print(f"\n--- Error processing document ---")
        import traceback
        traceback.print_exc() # Print full traceback for debugging
        print(f"Error details: {e}")
        print("-------------------------------")
        return 1

if __name__ == "__main__":
    sys.exit(main())
