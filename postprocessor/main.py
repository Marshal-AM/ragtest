import os
import sys
import asyncio
from datetime import datetime
from typing import Dict, Any, List
import json

from dotenv import load_dotenv
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from openai import OpenAI
from loguru import logger

# Load environment variables
load_dotenv()

# Configure logger
logger.remove(0)
logger.add(sys.stderr, level="DEBUG")

# Configuration
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017/")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

if not OPENAI_API_KEY:
    raise ValueError("OPENAI_API_KEY must be set in environment variables")

# Initialize clients
try:
    mongo_client = MongoClient(MONGODB_URI)
    mongo_client.admin.command('ping')
    db = mongo_client["DishaWidget"]
    conversation_collection = db["ConversationHistory"]
    analytics_collection = db["Analytics"]
    logger.info("✅ Connected to MongoDB successfully")
except Exception as e:
    logger.error(f"❌ Failed to connect to MongoDB: {e}")
    raise

# Initialize OpenAI client
openai_client = OpenAI(api_key=OPENAI_API_KEY)
logger.info("✅ OpenAI client initialized")


def format_conversation_for_analysis(conversation_doc: Dict[str, Any]) -> str:
    """Format conversation document for GPT-4o analysis"""
    conversation_messages = conversation_doc.get("conversation", [])
    
    formatted = "# Conversation Transcript\n\n"
    formatted += f"Room URL: {conversation_doc.get('room_url', 'N/A')}\n"
    formatted += f"Session Start: {conversation_doc.get('timestamp', 'N/A')}\n"
    formatted += f"Session End: {conversation_doc.get('session_end_time', 'N/A')}\n\n"
    formatted += "## Messages:\n\n"
    
    for idx, msg in enumerate(conversation_messages, 1):
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        formatted += f"{idx}. **{role.upper()}**: {content}\n\n"
    
    return formatted


def create_analysis_prompt(conversation_text: str) -> str:
    """Create the prompt for GPT-4o to generate analytics"""
    prompt = f"""You are an expert conversation analyst. Analyze the following conversation between a customer and Disha, an AI voice assistant.

{conversation_text}

Please provide a comprehensive analysis in the following JSON format. Be thorough and accurate in your assessment:

{{
  "call_quality_score": <0-100, overall quality of the conversation>,
  "engagement_score": <0-100, how engaged both parties were>,
  "caller_talk_percentage": <0-100, percentage of conversation from the assistant>,
  "client_talk_percentage": <0-100, percentage of conversation from the user>,
  "client_sentiment_index": <-1.0 to 1.0, client's overall sentiment>,
  "agent_sentiment_index": <-1.0 to 1.0, agent's overall sentiment>,
  "question_rate_per_minute": <number, average questions asked per minute>,
  "clarification_score": <0-100, how well clarifications were handled>,
  "objection_handling_effectiveness": <0-100, effectiveness in handling objections>,
  "clarity_index_wpm": <number, estimated words per minute for clarity>,
  "filler_word_percentage": <0-100, estimated percentage of filler words>,
  "interruptions_count": <number, count of interruptions>,
  "sentiment_bias": <-1.0 to 1.0, difference between client and agent sentiment>,
  "interest_moments": [<array of strings describing key moments of high interest>],
  "next_step_compliance": <true/false, whether next steps were clearly defined>,
  "call_duration_minutes": <number, estimated duration in minutes>,
  "topics_discussed": [
    {{
      "heading": "<topic heading>",
      "content": "<detailed description of what was discussed about this topic>"
    }}
  ],
  "action_items": [<array of strings listing concrete action items>],
  "call_summary": "<comprehensive summary of the entire conversation>"
}}

IMPORTANT:
- Be precise with numerical scores
- Ensure percentages add up correctly where applicable
- Provide meaningful insights in topics_discussed, action_items, and call_summary
- Base all metrics on the actual conversation content
- Return ONLY valid JSON, no additional text
"""
    return prompt


async def generate_analytics(conversation_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Use GPT-4o to generate analytics from conversation"""
    logger.info(f"Generating analytics for conversation: {conversation_doc.get('_id')}")
    
    try:
        # Format conversation for analysis
        conversation_text = format_conversation_for_analysis(conversation_doc)
        
        # Create prompt
        prompt = create_analysis_prompt(conversation_text)
        
        # Call GPT-4o
        logger.debug("Calling GPT-4o for analysis...")
        response = openai_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "system",
                    "content": "You are an expert conversation analyst. Provide accurate, detailed analysis in valid JSON format only."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            temperature=0.3,  # Lower temperature for more consistent analysis
            response_format={"type": "json_object"}
        )
        
        # Parse the response
        analytics_json = response.choices[0].message.content
        analytics = json.loads(analytics_json)
        
        logger.info("✅ Analytics generated successfully")
        logger.debug(f"Analytics preview: {json.dumps(analytics, indent=2)[:500]}...")
        
        return analytics
        
    except Exception as e:
        logger.error(f"❌ Error generating analytics: {e}", exc_info=True)
        raise


async def process_conversation(conversation_doc: Dict[str, Any]):
    """Process a conversation and store analytics"""
    try:
        conversation_id = conversation_doc.get("_id")
        logger.info(f"📊 Processing conversation: {conversation_id}")
        
        # Check if analytics already exist for this conversation
        existing_analytics = analytics_collection.find_one({"call_id": str(conversation_id)})
        if existing_analytics:
            logger.warning(f"⚠️  Analytics already exist for conversation {conversation_id}, skipping")
            return
        
        # Generate analytics using GPT-4o
        metrics = await generate_analytics(conversation_doc)
        
        # Prepare analytics document
        analytics_document = {
            "call_id": str(conversation_id),
            "analysis_timestamp": datetime.utcnow(),
            "metrics": metrics,
            "original_conversation_id": conversation_id,
            "room_url": conversation_doc.get("room_url"),
            "participant": conversation_doc.get("participant")
        }
        
        # Insert into Analytics collection
        result = analytics_collection.insert_one(analytics_document)
        logger.info(f"✅ Analytics saved to MongoDB with ID: {result.inserted_id}")
        
        # Log summary
        call_summary = metrics.get("call_summary", "N/A")
        logger.info(f"📝 Call Summary: {call_summary[:200]}...")
        
    except Exception as e:
        logger.error(f"❌ Error processing conversation: {e}", exc_info=True)


async def watch_conversations():
    """Watch for new conversation entries using MongoDB Change Streams"""
    logger.info("👀 Starting to watch for new conversations...")
    
    try:
        # Create a change stream on the ConversationHistory collection
        # Only watch for insert operations
        pipeline = [
            {
                "$match": {
                    "operationType": "insert"
                }
            }
        ]
        
        with conversation_collection.watch(pipeline) as stream:
            logger.info("🎯 Change stream opened. Waiting for new conversations...")
            
            for change in stream:
                try:
                    logger.info("🔔 New conversation detected!")
                    
                    # Get the full document
                    conversation_doc = change.get("fullDocument")
                    
                    if conversation_doc:
                        # Process the conversation asynchronously
                        await process_conversation(conversation_doc)
                    else:
                        logger.warning("⚠️  No document found in change event")
                        
                except Exception as e:
                    logger.error(f"❌ Error handling change event: {e}", exc_info=True)
                    # Continue watching even if one processing fails
                    continue
                    
    except PyMongoError as e:
        logger.error(f"❌ MongoDB error in change stream: {e}", exc_info=True)
        raise
    except Exception as e:
        logger.error(f"❌ Unexpected error in watch loop: {e}", exc_info=True)
        raise


async def process_existing_conversations():
    """Process any existing conversations that don't have analytics yet"""
    logger.info("🔍 Checking for existing conversations without analytics...")
    
    try:
        # Get all conversations
        conversations = list(conversation_collection.find())
        logger.info(f"Found {len(conversations)} total conversations")
        
        processed_count = 0
        skipped_count = 0
        
        for conversation in conversations:
            conversation_id = conversation.get("_id")
            
            # Check if analytics exist
            existing_analytics = analytics_collection.find_one({"call_id": str(conversation_id)})
            
            if existing_analytics:
                skipped_count += 1
                continue
            
            # Process conversation
            logger.info(f"Processing existing conversation: {conversation_id}")
            await process_conversation(conversation)
            processed_count += 1
            
            # Small delay to avoid rate limits
            await asyncio.sleep(1)
        
        logger.info(f"✅ Processed {processed_count} existing conversations, skipped {skipped_count}")
        
    except Exception as e:
        logger.error(f"❌ Error processing existing conversations: {e}", exc_info=True)


async def main():
    """Main function to run the postprocessor"""
    logger.info("=" * 60)
    logger.info("🚀 Disha Widget Analytics Postprocessor")
    logger.info("=" * 60)
    
    try:
        # First, process any existing conversations
        await process_existing_conversations()
        
        # Then start watching for new ones
        logger.info("\n" + "=" * 60)
        logger.info("👂 Now listening for new conversations...")
        logger.info("=" * 60 + "\n")
        
        await watch_conversations()
        
    except KeyboardInterrupt:
        logger.info("\n⚠️  Shutting down gracefully...")
    except Exception as e:
        logger.error(f"❌ Fatal error: {e}", exc_info=True)
        sys.exit(1)
    finally:
        mongo_client.close()
        logger.info("👋 MongoDB connection closed")


# Simple web server for container deployment
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Initialize FastAPI app
app = FastAPI(title="Disha Widget Postprocessor", description="Analytics postprocessor for Disha Widget conversations")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "ok",
        "service": "postprocessor"
    }

@app.get("/status")
async def get_status():
    """Get processor status"""
    return {
        "running": True,
        "service": "postprocessor"
    }

if __name__ == "__main__":
    # Run the web server for container deployment
    uvicorn.run(app, host="0.0.0.0", port=80)

