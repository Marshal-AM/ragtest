import os
import sys
import uuid
import atexit
from typing import List, Optional, Dict, Any
from datetime import datetime

import chromadb
from chromadb.config import Settings
from chromadb.utils import embedding_functions
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from loguru import logger
from dotenv import load_dotenv
from pyngrok import ngrok

# Load environment variables
load_dotenv()

# Configure logger
logger.remove(0)
logger.add(sys.stderr, level="DEBUG")

# Configuration
CHROMA_DB_PATH = os.getenv("CHROMA_DB_PATH", "./chroma_db")
COLLECTION_NAME = os.getenv("CHROMA_COLLECTION_NAME", "rag_documents")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "all-MiniLM-L6-v2")  # Default: sentence-transformers model
CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "1000"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "200"))

# Ngrok configuration
ngrok_tunnel = None

# Initialize FastAPI app
app = FastAPI(
    title="RAG Preprocessor",
    description="RAG engine using ChromaDB for document storage and retrieval",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize ChromaDB
try:
    # Create embedding function
    embedding_function = embedding_functions.SentenceTransformerEmbeddingFunction(
        model_name=EMBEDDING_MODEL
    )
    
    # Initialize ChromaDB client
    chroma_client = chromadb.PersistentClient(
        path=CHROMA_DB_PATH,
        settings=Settings(
            anonymized_telemetry=False,
            allow_reset=True
        )
    )
    
    # Get or create collection
    collection = chroma_client.get_or_create_collection(
        name=COLLECTION_NAME,
        embedding_function=embedding_function,
        metadata={"hnsw:space": "cosine"}  # Use cosine similarity
    )
    
    logger.info(f"✅ ChromaDB initialized successfully")
    logger.info(f"   Collection: {COLLECTION_NAME}")
    logger.info(f"   Embedding model: {EMBEDDING_MODEL}")
    logger.info(f"   Database path: {CHROMA_DB_PATH}")
    
except Exception as e:
    logger.error(f"❌ Failed to initialize ChromaDB: {e}")
    raise


# Pydantic models for request/response
class DocumentChunk(BaseModel):
    """Single document chunk to insert"""
    text: str = Field(..., description="The text content of the chunk")
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Optional metadata for the chunk")
    chunk_id: Optional[str] = Field(default=None, description="Optional custom chunk ID")


class DocumentInsertRequest(BaseModel):
    """Request to insert documents"""
    documents: List[DocumentChunk] = Field(..., description="List of document chunks to insert")
    batch_size: Optional[int] = Field(default=100, description="Batch size for insertion")


class TextInsertRequest(BaseModel):
    """Request to insert raw text (will be chunked automatically)"""
    text: str = Field(..., description="Raw text to chunk and insert")
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Metadata to attach to all chunks")
    chunk_size: Optional[int] = Field(default=None, description="Custom chunk size (overrides env var)")
    chunk_overlap: Optional[int] = Field(default=None, description="Custom chunk overlap (overrides env var)")


class QueryRequest(BaseModel):
    """Request to query for related chunks"""
    query: str = Field(..., description="Query text to search for")
    n_results: Optional[int] = Field(default=5, description="Number of results to return")
    where: Optional[Dict[str, Any]] = Field(default=None, description="Metadata filter (where clause)")
    include: Optional[List[str]] = Field(
        default=["documents", "metadatas", "distances"],
        description="What to include in response: documents, metadatas, distances, embeddings"
    )


class QueryResponse(BaseModel):
    """Response from query"""
    chunks: List[Dict[str, Any]] = Field(..., description="List of retrieved chunks with metadata")
    count: int = Field(..., description="Number of chunks returned")


class CollectionInfo(BaseModel):
    """Collection information"""
    name: str
    count: int
    embedding_model: str


class DeleteRequest(BaseModel):
    """Request to delete chunks"""
    ids: Optional[List[str]] = Field(default=None, description="List of chunk IDs to delete")
    where: Optional[Dict[str, Any]] = Field(default=None, description="Metadata filter (where clause)")


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, chunk_overlap: int = CHUNK_OVERLAP) -> List[str]:
    """
    Simple text chunking by character count with overlap.
    For production, consider using more sophisticated chunking (sentence-aware, etc.)
    """
    if len(text) <= chunk_size:
        return [text]
    
    chunks = []
    start = 0
    
    while start < len(text):
        end = start + chunk_size
        chunk = text[start:end]
        chunks.append(chunk)
        
        # Move start position forward by (chunk_size - overlap)
        start += chunk_size - chunk_overlap
        
        # Prevent infinite loop
        if start >= len(text):
            break
    
    return chunks


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    try:
        # Check if collection is accessible
        count = collection.count()
        return {
            "status": "ok",
            "service": "rag-preprocessor",
            "collection_count": count,
            "collection_name": COLLECTION_NAME
        }
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return JSONResponse(
            status_code=503,
            content={"status": "error", "error": str(e)}
        )


@app.get("/info")
async def get_collection_info():
    """Get collection information"""
    try:
        count = collection.count()
        return CollectionInfo(
            name=COLLECTION_NAME,
            count=count,
            embedding_model=EMBEDDING_MODEL
        )
    except Exception as e:
        logger.error(f"Failed to get collection info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/insert/chunks")
async def insert_chunks(request: DocumentInsertRequest):
    """
    Insert document chunks into ChromaDB.
    
    Use this endpoint when you have pre-chunked documents.
    """
    try:
        if not request.documents:
            raise HTTPException(status_code=400, detail="No documents provided")
        
        # Prepare data for batch insertion
        ids = []
        texts = []
        metadatas = []
        
        for doc in request.documents:
            chunk_id = doc.chunk_id or str(uuid.uuid4())
            ids.append(chunk_id)
            texts.append(doc.text)
            
            # Add timestamp to metadata
            metadata = doc.metadata or {}
            metadata["inserted_at"] = datetime.utcnow().isoformat()
            metadatas.append(metadata)
        
        # Insert in batches
        batch_size = request.batch_size or 100
        total_inserted = 0
        
        for i in range(0, len(ids), batch_size):
            batch_ids = ids[i:i + batch_size]
            batch_texts = texts[i:i + batch_size]
            batch_metadatas = metadatas[i:i + batch_size]
            
            collection.add(
                ids=batch_ids,
                documents=batch_texts,
                metadatas=batch_metadatas
            )
            total_inserted += len(batch_ids)
            logger.debug(f"Inserted batch: {len(batch_ids)} chunks")
        
        logger.info(f"✅ Inserted {total_inserted} chunks into collection")
        
        return {
            "status": "success",
            "inserted": total_inserted,
            "collection_count": collection.count()
        }
        
    except Exception as e:
        logger.error(f"❌ Error inserting chunks: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/insert/text")
async def insert_text(request: TextInsertRequest):
    """
    Insert raw text into ChromaDB.
    The text will be automatically chunked.
    
    Use this endpoint when you have raw text that needs chunking.
    """
    try:
        if not request.text or not request.text.strip():
            raise HTTPException(status_code=400, detail="No text provided")
        
        # Determine chunking parameters
        chunk_size = request.chunk_size or CHUNK_SIZE
        chunk_overlap = request.chunk_overlap or CHUNK_OVERLAP
        
        # Chunk the text
        chunks = chunk_text(request.text, chunk_size, chunk_overlap)
        logger.info(f"Chunked text into {len(chunks)} chunks")
        
        # Prepare data for insertion
        ids = []
        texts = []
        metadatas = []
        
        for idx, chunk in enumerate(chunks):
            chunk_id = str(uuid.uuid4())
            ids.append(chunk_id)
            texts.append(chunk)
            
            # Add metadata
            metadata = request.metadata.copy() if request.metadata else {}
            metadata["chunk_index"] = idx
            metadata["total_chunks"] = len(chunks)
            metadata["inserted_at"] = datetime.utcnow().isoformat()
            metadatas.append(metadata)
        
        # Insert all chunks
        collection.add(
            ids=ids,
            documents=texts,
            metadatas=metadatas
        )
        
        logger.info(f"✅ Inserted {len(chunks)} chunks from text")
        
        return {
            "status": "success",
            "chunks_created": len(chunks),
            "inserted": len(ids),
            "collection_count": collection.count()
        }
        
    except Exception as e:
        logger.error(f"❌ Error inserting text: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/query", response_model=QueryResponse)
async def query_chunks(request: QueryRequest):
    """
    Query ChromaDB for related chunks based on semantic similarity.
    
    Returns the most relevant chunks for the given query.
    """
    try:
        if not request.query or not request.query.strip():
            raise HTTPException(status_code=400, detail="Query text is required")
        
        # Build query parameters
        n_results = min(request.n_results or 5, 100)  # Cap at 100
        
        # Perform query
        results = collection.query(
            query_texts=[request.query],
            n_results=n_results,
            where=request.where,
            include=request.include
        )
        
        # Format response
        chunks = []
        
        # Handle response structure (ChromaDB returns lists)
        documents = results.get("documents", [[]])[0] if results.get("documents") else []
        metadatas = results.get("metadatas", [[]])[0] if results.get("metadatas") else []
        distances = results.get("distances", [[]])[0] if results.get("distances") else []
        ids = results.get("ids", [[]])[0] if results.get("ids") else []
        
        for idx in range(len(documents)):
            chunk_data = {
                "id": ids[idx] if idx < len(ids) else None,
                "text": documents[idx] if idx < len(documents) else "",
                "metadata": metadatas[idx] if idx < len(metadatas) else {},
                "distance": distances[idx] if idx < len(distances) else None,
                "similarity": 1 - distances[idx] if idx < len(distances) else None  # Convert distance to similarity
            }
            chunks.append(chunk_data)
        
        logger.info(f"✅ Query returned {len(chunks)} chunks")
        
        return QueryResponse(
            chunks=chunks,
            count=len(chunks)
        )
        
    except Exception as e:
        logger.error(f"❌ Error querying chunks: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/delete")
async def delete_chunks(request: DeleteRequest):
    """
    Delete chunks from ChromaDB.
    
    Either provide specific IDs or a metadata filter (where clause).
    """
    try:
        if not request.ids and not request.where:
            raise HTTPException(
                status_code=400,
                detail="Either 'ids' or 'where' filter must be provided"
            )
        
        if request.ids:
            collection.delete(ids=request.ids)
            logger.info(f"✅ Deleted {len(request.ids)} chunks by ID")
        else:
            collection.delete(where=request.where)
            logger.info(f"✅ Deleted chunks matching where clause")
        
        return {
            "status": "success",
            "collection_count": collection.count()
        }
        
    except Exception as e:
        logger.error(f"❌ Error deleting chunks: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/count")
async def get_count():
    """Get the total number of chunks in the collection"""
    try:
        count = collection.count()
        return {
            "count": count,
            "collection_name": COLLECTION_NAME
        }
    except Exception as e:
        logger.error(f"Failed to get count: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/reset")
async def reset_collection():
    """
    Reset/clear the entire collection.
    WARNING: This will delete all data!
    """
    try:
        chroma_client.delete_collection(name=COLLECTION_NAME)
        
        # Recreate collection
        global collection
        collection = chroma_client.get_or_create_collection(
            name=COLLECTION_NAME,
            embedding_function=embedding_function,
            metadata={"hnsw:space": "cosine"}
        )
        
        logger.warning(f"⚠️  Collection {COLLECTION_NAME} has been reset")
        
        return {
            "status": "success",
            "message": f"Collection {COLLECTION_NAME} has been reset",
            "collection_count": 0
        }
        
    except Exception as e:
        logger.error(f"❌ Error resetting collection: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


def start_ngrok_tunnel(port=8000):
    """Start ngrok tunnel for the FastAPI service"""
    global ngrok_tunnel
    ngrok_auth_token = os.getenv("NGROK_AUTH_TOKEN")
    
    if ngrok_auth_token:
        ngrok.set_auth_token(ngrok_auth_token)
        logger.info("Using ngrok auth token from environment")
    else:
        logger.warning("NGROK_AUTH_TOKEN not set in environment, using free ngrok (may have limitations)")
    
    try:
        ngrok_tunnel = ngrok.connect(port, "http")
        public_url = ngrok_tunnel.public_url
        
        logger.info("=" * 60)
        logger.info("🚀 ngrok tunnel started successfully!")
        logger.info(f"📞 Public URL: {public_url}")
        logger.info(f"🌐 Insert text: {public_url}/insert/text")
        logger.info(f"🔍 Query chunks: {public_url}/query")
        logger.info(f"💚 Health check: {public_url}/health")
        logger.info("=" * 60)
        
        atexit.register(cleanup_ngrok)
        return public_url
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Failed to start ngrok tunnel: {error_msg}")
        
        # Check if it's a version error
        if "too old" in error_msg.lower() or "minimum" in error_msg.lower():
            logger.error("=" * 60)
            logger.error("❌ ngrok agent version is too old!")
            logger.error("💡 Solution: Update pyngrok to the latest version:")
            logger.error("   pip install --upgrade pyngrok")
            logger.error("=" * 60)
        
        return None


def cleanup_ngrok():
    """Clean up ngrok tunnel on exit"""
    global ngrok_tunnel
    if ngrok_tunnel:
        try:
            ngrok.disconnect(ngrok_tunnel.public_url)
            ngrok.kill()
            logger.info("ngrok tunnel closed")
        except Exception as e:
            logger.error(f"Error closing ngrok tunnel: {e}")


@app.on_event("startup")
async def startup_event():
    """Startup event to initialize ngrok tunnel"""
    import uvicorn
    
    # Try to get port from uvicorn server context, fallback to env var or default
    try:
        # Get the port from the running server
        server = uvicorn.Server
        port = int(os.getenv("PORT", "8000"))  # Default to 8000 to match uvicorn default
    except:
        port = int(os.getenv("PORT", "8000"))
    
    logger.info("=" * 60)
    logger.info("🚀 RAG Preprocessor Service")
    logger.info("=" * 60)
    logger.info(f"📋 Collection: {COLLECTION_NAME}")
    logger.info(f"📊 Current chunks: {collection.count()}")
    logger.info(f"🌐 Server running on port {port}")
    logger.info("=" * 60)
    
    # Start ngrok tunnel
    try:
        public_url = start_ngrok_tunnel(port)
        if public_url:
            logger.info("🎉 Service is accessible via ngrok!")
            logger.info(f"📋 Make requests to: {public_url}")
    except Exception as e:
        logger.error(f"Failed to start ngrok tunnel: {e}")
        logger.warning("⚠️  Continuing without ngrok. Service will only be accessible locally.")


@app.on_event("shutdown")
async def shutdown_event():
    """Shutdown event to clean up ngrok tunnel"""
    cleanup_ngrok()


if __name__ == "__main__":
    import uvicorn
    
    port = int(os.getenv("PORT", 8002))
    uvicorn.run(app, host="0.0.0.0", port=port)

