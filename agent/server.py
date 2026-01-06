import os
import sys
import asyncio
import aiohttp
import time
import json
import atexit
import base64
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()

# Try to import SYSTEM_PROMPT as fallback, but make it optional
try:
    from system_prompt import SYSTEM_PROMPT
except ImportError:
    # If system_prompt.py is not available, use a minimal fallback
    # This allows the server to run even if the file is missing
    # Langfuse will be the primary source anyway
    SYSTEM_PROMPT = """You are Arca, an intelligent customer service agent for Disha Communications.
    You help customers with questions about Disha's services, products, and capabilities.
    Always be helpful, professional, and use the knowledge base tool when needed."""
    import warnings
    warnings.warn("system_prompt.py not found. Using minimal fallback. Ensure Langfuse is configured properly.")

from pymongo import MongoClient
from langfuse_client import langfuse_client

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pyngrok import ngrok

from pipecat.frames.frames import EndFrame, LLMRunFrame, LLMMessagesFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.services.google.gemini_live.llm_vertex import GeminiLiveVertexLLMService
from pipecat.transports.services.daily import DailyParams, DailyTransport
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.utils.tracing.setup import setup_tracing

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

from loguru import logger

logger.remove(0)
logger.add(sys.stderr, level="DEBUG")

# Initialize Langfuse SDK v3 (OpenTelemetry-based)
# This automatically sets up OpenTelemetry tracer provider with LangfuseSpanProcessor
# All Pipecat OpenTelemetry spans will be automatically captured
try:
    from langfuse import get_client, observe
    langfuse = get_client()  # Sets up OpenTelemetry automatically
    logger.info("✅ Langfuse SDK v3 initialized (OpenTelemetry-based)")
except ImportError:
    logger.warning("Langfuse SDK v3 not available. Install with: pip install langfuse>=3.0.0")
    langfuse = None
    observe = lambda **kwargs: lambda func: func  # No-op decorator
except Exception as e:
    logger.error(f"Failed to initialize Langfuse SDK: {e}")
    langfuse = None
    observe = lambda **kwargs: lambda func: func  # No-op decorator

ngrok_tunnel = None
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DAILY_API_KEY = os.getenv("DAILY_API_KEY", "")
GOOGLE_CLOUD_PROJECT_ID = os.getenv("GOOGLE_CLOUD_PROJECT_ID", "")
GOOGLE_CLOUD_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
GOOGLE_VERTEX_CREDENTIALS = os.getenv("GOOGLE_VERTEX_CREDENTIALS", "")
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")

LANGFUSE_ENABLED = os.getenv("LANGFUSE_ENABLED") == "true"
LANGFUSE_PUBLIC_KEY = os.getenv("LANGFUSE_PUBLIC_KEY", "")
LANGFUSE_SECRET_KEY = os.getenv("LANGFUSE_SECRET_KEY", "")
LANGFUSE_HOST = os.getenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
LANGFUSE_PROMPT_NAME = os.getenv("LANGFUSE_PROMPT_NAME", "disha-optimised")
LANGFUSE_PROMPT_LABEL = os.getenv("LANGFUSE_PROMPT_LABEL", "production")
LANGFUSE_CACHE_TTL_SECONDS = int(os.getenv("LANGFUSE_CACHE_TTL_SECONDS", "300"))

# RAG Preprocessor configuration
RAG_PREPROCESSOR_URL = os.getenv("RAG_PREPROCESSOR_URL", "https://f32ae051e665.ngrok-free.app")

# Initialize Pipecat OpenTelemetry tracing for Langfuse
IS_TRACING_ENABLED = False
if LANGFUSE_ENABLED and LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY:
    try:
        # Build Basic Auth header for Langfuse
        langfuse_auth = base64.b64encode(
            f"{LANGFUSE_PUBLIC_KEY}:{LANGFUSE_SECRET_KEY}".encode()
        ).decode()
        
        # Create OTLP exporter pointing to Langfuse
        otlp_exporter = OTLPSpanExporter(
            endpoint=f"{LANGFUSE_HOST}/api/public/otel/v1/traces",
            headers={
                "Authorization": f"Basic {langfuse_auth}"
            }
        )
        
        # Set up Pipecat's built-in tracing
        setup_tracing(
            service_name="disha-widget-agent",
            exporter=otlp_exporter,
            console_export=bool(os.getenv("OTEL_CONSOLE_EXPORT", "false")),
        )
        IS_TRACING_ENABLED = True
        logger.info("✅ Pipecat OpenTelemetry tracing initialized for Langfuse")
    except Exception as e:
        logger.error(f"Failed to initialize Pipecat tracing: {e}")
        logger.warning("Continuing without Pipecat tracing")

if not DAILY_API_KEY:
    raise ValueError("DAILY_API_KEY must be set")
if not GOOGLE_CLOUD_PROJECT_ID:
    raise ValueError("GOOGLE_CLOUD_PROJECT_ID must be set")
if not GOOGLE_VERTEX_CREDENTIALS:
    raise ValueError("GOOGLE_VERTEX_CREDENTIALS must be set")

try:
    mongo_client = MongoClient(MONGODB_URI)
    mongo_client.admin.command('ping')
    db = mongo_client["DishaWidget"]
    conversation_collection = db["ConversationHistory"]
    logger.info("✅ Connected to MongoDB successfully")
except Exception as e:
    logger.error(f"❌ Failed to connect to MongoDB: {e}")
    logger.warning("⚠️  Continuing without MongoDB. Conversation history will not be saved.")
    mongo_client = None
    db = None
    conversation_collection = None


def start_ngrok_tunnel(port=8000):
    global ngrok_tunnel
    ngrok_auth_token = os.getenv("NGROK_AUTH_TOKEN")
    
    if ngrok_auth_token:
        ngrok.set_auth_token(ngrok_auth_token)
        logger.info("Using ngrok auth token from environment")
    else:
        logger.warning("NGROK_AUTH_TOKEN not set in environment, using free ngrok (may have limitations)")
    
    ngrok_tunnel = ngrok.connect(port, "http")
    public_url = ngrok_tunnel.public_url
    
    logger.info("=" * 60)
    logger.info("🚀 ngrok tunnel started successfully!")
    logger.info(f"📞 Public URL: {public_url}")
    logger.info(f"🌐 Access your bot at: {public_url}/start")
    logger.info(f"💚 Health check: {public_url}/health")
    logger.info("=" * 60)
    
    atexit.register(cleanup_ngrok)
    return public_url


def cleanup_ngrok():
    global ngrok_tunnel
    if ngrok_tunnel:
        try:
            ngrok.disconnect(ngrok_tunnel.public_url)
            ngrok.kill()
            logger.info("ngrok tunnel closed")
        except Exception as e:
            logger.error(f"Error closing ngrok tunnel: {e}")


def fix_credentials():
    creds = GOOGLE_VERTEX_CREDENTIALS
    
    if not creds:
        raise ValueError("GOOGLE_VERTEX_CREDENTIALS environment variable is not set")
    
    creds = creds.strip()
    
    # Remove surrounding quotes if present
    if (creds.startswith('"') and creds.endswith('"')) or (creds.startswith("'") and creds.endswith("'")):
        creds = creds[1:-1]
    
    # Try to parse as JSON
    if creds.startswith('{') or creds.startswith('['):
        try:
            # First try direct JSON parsing
            creds_dict = json.loads(creds)
        except json.JSONDecodeError as e:
            # If that fails, try to fix common JSON issues
            try:
                import re
                # Fix unquoted keys (only match keys after { or ,, not values)
                # This regex only matches keys, not string values
                fixed_creds = re.sub(r'([{,]\s*)(\w+)(\s*:)', r'\1"\2"\3', creds)
                creds_dict = json.loads(fixed_creds)
            except (json.JSONDecodeError, Exception):
                # If still fails, pass to file path check below
                # Log the original error for debugging
                logger.debug(f"JSON parse failed, will try file path. Original error: {e}")
                pass
            else:
                # Successfully parsed after fixing
                logger.info("Fixed JSON formatting issues in credentials")
                if "private_key" in creds_dict:
                    creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
                return json.dumps(creds_dict)
        else:
            # Successfully parsed on first try
            if "private_key" in creds_dict:
                creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
            return json.dumps(creds_dict)
    
    file_path = None
    script_dir = os.path.dirname(os.path.abspath(__file__))
    
    if os.path.isabs(creds):
        if os.path.isfile(creds):
            file_path = creds
    elif os.path.isfile(creds):
        file_path = os.path.abspath(creds)
    else:
        potential_path = os.path.join(script_dir, creds)
        if os.path.isfile(potential_path):
            file_path = potential_path
    
    if not file_path and creds.endswith('.json'):
        potential_path = os.path.join(script_dir, creds)
        if os.path.isfile(potential_path):
            file_path = potential_path
    
    if file_path and os.path.isfile(file_path):
        try:
            with open(file_path, 'r') as f:
                creds_dict = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError) as e:
            raise ValueError(f"Failed to read credentials from file '{file_path}': {e}") from e
    else:
        # Last attempt: try to fix and parse JSON
        try:
            creds_dict = json.loads(creds)
        except json.JSONDecodeError:
            # Try to fix common JSON issues (unquoted keys, etc.)
            try:
                import re
                # Fix unquoted keys (e.g., {type:...} -> {"type":...})
                # This handles cases where keys might not be quoted
                fixed_creds = re.sub(r'([{,]\s*)(\w+)(\s*:)', r'\1"\2"\3', creds)
                creds_dict = json.loads(fixed_creds)
            except (json.JSONDecodeError, Exception) as e:
                # Escape curly braces for safe logging
                creds_preview = creds[:100].replace('{', '{{').replace('}', '}}')
                raise ValueError(f"GOOGLE_VERTEX_CREDENTIALS is not valid JSON and not a valid file path. Value preview: {creds_preview}... Error: {e}") from e
    
    if "private_key" in creds_dict:
        creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")

    return json.dumps(creds_dict)


async def create_daily_room() -> tuple[str, str]:
    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://api.daily.co/v1/rooms",
            headers={
                "Authorization": f"Bearer {DAILY_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "properties": {
                    "exp": int(time.time()) + 3600,
                    "enable_chat": False,
                    "enable_emoji_reactions": False,
                }
            },
        ) as response:
            if response.status != 200:
                error_text = await response.text()
                logger.error(f"Failed to create room: {response.status} - {error_text}")
                raise Exception(f"Failed to create Daily room: {response.status}")
            
            room_data = await response.json()
            logger.debug(f"Room data: {room_data}")
            
            room_url = room_data.get("url")
            room_name = room_data.get("name")
            
            if not room_url or not room_name:
                logger.error(f"Missing url or name in room response: {room_data}")
                raise Exception("Invalid room data from Daily API")

        async with session.post(
            "https://api.daily.co/v1/meeting-tokens",
            headers={
                "Authorization": f"Bearer {DAILY_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "properties": {
                    "room_name": room_name,
                    "is_owner": True,
                }
            },
        ) as response:
            if response.status != 200:
                error_text = await response.text()
                logger.error(f"Failed to create token: {response.status} - {error_text}")
                raise Exception(f"Failed to create Daily token: {response.status}")
            
            token_data = await response.json()
            logger.debug(f"Token data: {token_data}")
            token = token_data.get("token")
            
            if not token:
                logger.error(f"Missing token in response: {token_data}")
                raise Exception("Invalid token data from Daily API")

    logger.info(f"Successfully created room: {room_url}")
    return room_url, token


async def query_rag_preprocessor(query: str) -> str:
    """
    Query the RAG preprocessor to retrieve relevant information about Disha Communications.
    
    This function searches the knowledge base for information related to the user's query
    about Disha Communications, including services, products, company information, etc.
    
    Args:
        query: The user's question or query about Disha Communications
        
    Returns:
        A formatted string containing relevant information chunks from the knowledge base
    """
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{RAG_PREPROCESSOR_URL}/query",
                json={"query": query, "n_results": 5},
                headers={"Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    logger.error(f"RAG query failed: {response.status} - {error_text}")
                    return f"Unable to retrieve information at this time. Error: {response.status}"
                
                data = await response.json()
                chunks = data.get("chunks", [])
                
                if not chunks:
                    return "No relevant information found in the knowledge base."
                
                # Format the chunks into a readable response
                formatted_info = "Here is relevant information from our knowledge base:\n\n"
                for idx, chunk in enumerate(chunks, 1):
                    text = chunk.get("text", "")
                    similarity = chunk.get("similarity", 0)
                    formatted_info += f"[Source {idx}] (Relevance: {similarity:.2%})\n{text}\n\n"
                
                logger.info(f"✅ RAG query successful: Retrieved {len(chunks)} chunks for query: {query[:50]}...")
                return formatted_info
                
    except asyncio.TimeoutError:
        logger.error("RAG query timed out")
        return "The information service is currently unavailable. Please try again later."
    except Exception as e:
        logger.error(f"Error querying RAG preprocessor: {e}", exc_info=True)
        return f"Unable to retrieve information at this time. Error: {str(e)}"


async def save_conversation_to_mongodb(context: LLMContext, room_url: str, participant_info: dict):
    if conversation_collection is None:
        logger.warning("MongoDB not available, skipping conversation save")
        return
    
    try:
        conversation_messages = context.messages if hasattr(context, 'messages') else []
        
        conversation_document = {
            "room_url": room_url,
            "participant": participant_info,
            "conversation": conversation_messages,
            "timestamp": datetime.utcnow(),
            "session_end_time": datetime.utcnow()
        }
        
        result = conversation_collection.insert_one(conversation_document)
        logger.info(f"✅ Conversation saved to MongoDB with ID: {result.inserted_id}")
        logger.debug(f"Saved {len(conversation_messages)} messages")
        
    except Exception as e:
        logger.error(f"❌ Failed to save conversation to MongoDB: {e}", exc_info=True)


@observe(name="conversation_session")
async def run_bot(room_url: str, token: str):
    """
    Run the voice bot for a Daily.co room.
    
    This function is decorated with @observe() which creates a root trace.
    All Pipecat OpenTelemetry spans will automatically nest under this trace.
    """
    transport = None
    try:
        logger.info(f"Starting bot for room: {room_url}")
        
        transport = DailyTransport(
            room_url,
            token,
            "Disha Voice Bot",
            DailyParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                video_out_enabled=False,
                vad_analyzer=SileroVADAnalyzer(
                    params=VADParams(
                        stop_secs=0.3,
                        min_volume=0.5,
                    )
                ),
                transcription_enabled=True,
            ),
        )

        project_id = GOOGLE_CLOUD_PROJECT_ID
        location = GOOGLE_CLOUD_LOCATION
        model_id = "gemini-live-2.5-flash-preview-native-audio-09-2025"
        model_path = f"projects/{project_id}/locations/{location}/publishers/google/models/{model_id}"
        
        logger.info(f"Using Vertex AI model: {model_path}")

        # Fetch system prompt from Langfuse with fallback to local prompt
        try:
            system_instruction = await langfuse_client.get_prompt(
                prompt_name=LANGFUSE_PROMPT_NAME,
                label=LANGFUSE_PROMPT_LABEL,
                fallback=SYSTEM_PROMPT
            )
            logger.info(f"✅ Using prompt from Langfuse (label: {LANGFUSE_PROMPT_LABEL})")
        except Exception as e:
            logger.warning(f"Failed to fetch prompt from Langfuse, using local fallback: {e}")
            system_instruction = SYSTEM_PROMPT

        # Get temperature from environment or use default (lower temperature for better instruction following)
        temperature = float(os.getenv("LLM_TEMPERATURE", "0.1"))
        logger.info(f"Using LLM temperature: {temperature}")

        # Define the RAG query tool for Gemini using Vertex AI format
        try:
            from vertexai.generative_models import FunctionDeclaration, Tool
            
            rag_query_function = FunctionDeclaration(
                name="query_disha_knowledge_base",
                description="Search the Disha Communications knowledge base for information about the company, services, products, pricing, capabilities, leadership, contact information, or any other details about Disha Communications. Use this tool whenever a user asks questions about Disha, our services, company information, or anything related to our business.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "The user's question or query about Disha Communications. Extract the key information the user is asking about."
                        }
                    },
                    "required": ["query"]
                }
            )
            
            rag_tool = Tool(function_declarations=[rag_query_function])
            
            # Create a function handler for the RAG tool
            async def handle_rag_function_call(function_name: str, args: dict) -> dict:
                """Handle function calls from Gemini"""
                if function_name == "query_disha_knowledge_base":
                    query = args.get("query", "")
                    if not query:
                        return {"result": "No query provided"}
                    
                    result = await query_rag_preprocessor(query)
                    return {"result": result}
                else:
                    return {"result": f"Unknown function: {function_name}"}
            
            llm = GeminiLiveVertexLLMService(
                credentials=fix_credentials(),
                project_id=project_id,
                location=location,
                model=model_path,
                system_instruction=system_instruction,
                voice_id="Aoede",
                temperature=temperature,
                tools=[rag_tool],
            )
            
            # Register the function handler if the method exists
            if hasattr(llm, 'register_function_handler'):
                llm.register_function_handler(handle_rag_function_call)
            
            logger.info("✅ RAG query tool registered with Gemini Live")
        except ImportError:
            logger.warning("Vertex AI function calling not available. RAG tool will not be registered.")
            llm = GeminiLiveVertexLLMService(
                credentials=fix_credentials(),
                project_id=project_id,
                location=location,
                model=model_path,
                system_instruction=system_instruction,
                voice_id="Aoede",
                temperature=temperature,
            )
        except Exception as e:
            logger.error(f"Failed to register RAG tool: {e}")
            logger.warning("Continuing without RAG tool")
            llm = GeminiLiveVertexLLMService(
                credentials=fix_credentials(),
                project_id=project_id,
                location=location,
                model=model_path,
                system_instruction=system_instruction,
                voice_id="Aoede",
                temperature=temperature,
            )

        # MODIFIED: Create context WITHOUT initial messages
        # The greeting will be triggered via LLMMessagesFrame
        context = LLMContext()
        context_aggregator = LLMContextAggregatorPair(context)

        pipeline = Pipeline(
            [
                transport.input(),
                context_aggregator.user(),
                llm,
                transport.output(),
                context_aggregator.assistant(),
            ]
        )

        task = PipelineTask(
            pipeline,
            params=PipelineParams(
                audio_in_sample_rate=16000,
                audio_out_sample_rate=16000,
                enable_metrics=True,
                enable_usage_metrics=True,
            ),
            enable_tracing=IS_TRACING_ENABLED,
        )

        @transport.event_handler("on_first_participant_joined")
        async def on_first_participant_joined(transport, participant):
            logger.info(f"First participant joined: {participant}")
            await transport.capture_participant_transcription(participant["id"])
            
            # Update trace metadata (trace already created by @observe() decorator)
            # Pipecat's OpenTelemetry spans will automatically nest under this trace
            if langfuse:
                try:
                    langfuse.update_current_trace(
                        name=f"conversation_{room_url.split('/')[-1]}",
                        user_id=participant.get("id"),
                        session_id=room_url,
                        metadata={
                            "room_url": room_url,
                            "participant": participant,
                            "model_path": model_path,
                            "temperature": temperature,
                            "prompt_label": LANGFUSE_PROMPT_LABEL,
                            "session_start": datetime.utcnow().isoformat()
                        }
                    )
                    logger.info(f"✅ Langfuse trace metadata updated")
                except Exception as e:
                    logger.error(f"Failed to update Langfuse trace: {e}")
            
            # MODIFIED: Wait longer for audio setup and use LLMMessagesFrame
            await asyncio.sleep(1.0)
            try:
                # Create the greeting message
                greeting_messages = [
                    {
                        "role": "user",
                        "content": "Please greet the user warmly with 'Thank you for connecting with Disha' and ask them how you can assist. Keep it brief and friendly."
                    }
                ]
                
                # Queue both the messages and the run frame
                await task.queue_frames([
                    LLMMessagesFrame(greeting_messages),
                    LLMRunFrame()
                ])
                logger.info("✅ Initial greeting triggered successfully")
            except Exception as e:
                logger.error(f"❌ Error sending greeting: {e}", exc_info=True)

        @transport.event_handler("on_participant_left")
        async def on_participant_left(transport, participant, reason):
            logger.info(f"Participant left: {participant}, reason: {reason}")
            
            # Update trace with final conversation summary
            # Pipecat spans are already captured automatically via OpenTelemetry
            if langfuse:
                try:
                    # Get conversation messages from context
                    conversation_messages = context.messages if hasattr(context, 'messages') else []
                    
                    # Update trace with final output and metadata
                    langfuse.update_current_trace(
                        output={
                            "total_messages": len(conversation_messages),
                            "user_messages": [msg for msg in conversation_messages if msg.get("role") == "user"],
                            "assistant_messages": [msg for msg in conversation_messages if msg.get("role") == "assistant"]
                        },
                        metadata={
                            "session_end": datetime.utcnow().isoformat(),
                            "reason": reason,
                            "total_messages": len(conversation_messages),
                            "room_url": room_url
                        }
                    )
                    
                    # Flush trace data to ensure it's sent
                    langfuse.flush()
                    logger.info(f"✅ Langfuse trace updated with conversation summary")
                except Exception as e:
                    logger.error(f"Failed to finalize Langfuse trace: {e}")
            
            try:
                await save_conversation_to_mongodb(context, room_url, participant)
            except Exception as e:
                logger.error(f"Error saving conversation history: {e}")
            
            await task.queue_frame(EndFrame())

        @transport.event_handler("on_participant_joined")
        async def on_participant_joined(transport, participant):
            logger.info(f"Participant joined: {participant}")
            await transport.capture_participant_transcription(participant["id"])

        logger.info("Starting pipeline runner")
        runner = PipelineRunner()
        await runner.run(task)
        
        logger.info("Pipeline runner completed")

    except Exception as e:
        # Use logger.exception to avoid formatting issues with exception messages
        logger.exception("Error running bot")
        raise
    finally:
        if transport:
            try:
                logger.info("Cleaning up transport")
                await transport.cleanup()
            except Exception as e:
                logger.error(f"Error cleaning up transport: {e}")


@app.post("/start")
async def start_session(request: Request):
    try:
        logger.info("Creating Daily room and starting bot...")
        
        room_url, token = await create_daily_room()
        logger.info(f"Created room: {room_url}")

        asyncio.create_task(run_bot(room_url, token))

        return JSONResponse(
            content={
                "room_url": room_url,
                "token": token,
            }
        )

    except Exception as e:
        logger.error(f"Error starting session: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": str(e)},
        )


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.on_event("startup")
async def startup_event():
    try:
        await langfuse_client.pre_fetch_prompt(
            prompt_name=LANGFUSE_PROMPT_NAME,
            label=LANGFUSE_PROMPT_LABEL,
            fallback=SYSTEM_PROMPT
        )
    except Exception as e:
        logger.warning(f"Failed to pre-fetch prompt during startup: {e}")
    
    try:
        langfuse_client.start_background_refresh()
        logger.info("✅ Background prompt refresh started")
    except Exception as e:
        logger.error(f"Failed to start background refresh: {e}")


@app.on_event("shutdown")
async def shutdown_event():
    try:
        langfuse_client.stop_background_refresh()
    except Exception as e:
        logger.error(f"Error stopping background refresh: {e}")
    
    # Flush any pending Langfuse events (both prompt client and tracing SDK)
    try:
        langfuse_client.flush()
        if langfuse:
            langfuse.flush()
        logger.info("✅ Langfuse events flushed")
    except Exception as e:
        logger.error(f"Error flushing Langfuse events: {e}")


if __name__ == "__main__":
    import uvicorn
    
    port = int(os.getenv("PORT",8001))
    
    try:
        public_url = start_ngrok_tunnel(port)
        logger.info("🎉 Bot is ready to accept connections!")
        logger.info(f"📋 Make POST requests to: {public_url}/start")
    except Exception as e:
        logger.error(f"Failed to start ngrok tunnel: {e}")
        logger.warning("⚠️  Continuing without ngrok. Bot will only be accessible locally.")
    
    uvicorn.run(app, host="0.0.0.0", port=port)
