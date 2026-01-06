import os
import asyncio
from typing import Optional, Dict, Any
from datetime import datetime, timedelta
from loguru import logger

try:
    from langfuse import Langfuse
    LANGFUSE_AVAILABLE = True
except ImportError:
    LANGFUSE_AVAILABLE = False
    logger.warning("Langfuse package not installed. Prompt versioning will be disabled.")


class LangfuseClient:
    """
    Singleton Langfuse client with prompt caching and background refresh.
    """
    
    _instance: Optional['LangfuseClient'] = None
    _lock = asyncio.Lock()
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    
    def __init__(self):
        # Only initialize once
        if hasattr(self, '_initialized'):
            return
        
        self._initialized = True
        self._client: Optional[Langfuse] = None
        self._prompt_cache: Dict[str, Any] = {}
        self._cache_timestamps: Dict[str, datetime] = {}
        self._background_task: Optional[asyncio.Task] = None
        
        # Configuration from environment
        self.enabled = os.getenv("LANGFUSE_ENABLED", "true").lower() == "true"
        self.public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "")
        self.secret_key = os.getenv("LANGFUSE_SECRET_KEY", "")
        self.host = os.getenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
        self.prompt_name = os.getenv("LANGFUSE_PROMPT_NAME", "disha-system-prompt")
        self.prompt_label = os.getenv("LANGFUSE_PROMPT_LABEL", "production")
        self.cache_ttl_seconds = int(os.getenv("LANGFUSE_CACHE_TTL_SECONDS", "300"))
        self.refresh_interval_seconds = 60  # Check for updates every 60 seconds
        
        # Initialize client if enabled and available
        if self.enabled and LANGFUSE_AVAILABLE:
            self._initialize_client()
        elif self.enabled and not LANGFUSE_AVAILABLE:
            logger.error("Langfuse is enabled but package not installed. Install with: pip install langfuse")
            self.enabled = False
        elif not self.enabled:
            logger.info("Langfuse is disabled via LANGFUSE_ENABLED=false")
    
    def _initialize_client(self):
        """Initialize the Langfuse client."""
        try:
            if not self.public_key or not self.secret_key:
                logger.error("Langfuse credentials not set. Please set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")
                self.enabled = False
                return
            
            self._client = Langfuse(
                public_key=self.public_key,
                secret_key=self.secret_key,
                host=self.host
            )
            logger.info(f"✅ Langfuse client initialized (host: {self.host})")
        except Exception as e:
            logger.error(f"❌ Failed to initialize Langfuse client: {e}")
            self.enabled = False
    
    def _is_cache_valid(self, cache_key: str) -> bool:
        """Check if cached prompt is still valid."""
        if cache_key not in self._cache_timestamps:
            return False
        
        age = datetime.now() - self._cache_timestamps[cache_key]
        return age.total_seconds() < self.cache_ttl_seconds
    
    async def get_prompt(
        self,
        prompt_name: Optional[str] = None,
        label: Optional[str] = None,
        fallback: Optional[str] = None
    ) -> str:
        """
        Get prompt from Langfuse with caching and fallback.
        
        Args:
            prompt_name: Name of the prompt (defaults to configured name)
            label: Label/version of the prompt (defaults to configured label)
            fallback: Fallback prompt text if Langfuse fails
        
        Returns:
            Prompt text (from Langfuse, cache, or fallback)
        """
        prompt_name = prompt_name or self.prompt_name
        label = label or self.prompt_label
        cache_key = f"{prompt_name}:{label}"
        
        # If Langfuse is disabled, return fallback immediately
        if not self.enabled:
            if fallback:
                return fallback
            raise ValueError("Langfuse is disabled and no fallback provided")
        
        # Check cache first
        if self._is_cache_valid(cache_key):
            logger.debug(f"Using cached prompt: {cache_key}")
            return self._prompt_cache[cache_key]
        
        # Fetch from Langfuse
        try:
            prompt_obj = self._client.get_prompt(
                name=prompt_name,
                label=label,
                cache_ttl_seconds=self.cache_ttl_seconds
            )
            
            # Extract prompt text (handle different prompt types)
            if hasattr(prompt_obj, 'prompt'):
                prompt_text = prompt_obj.prompt
            elif hasattr(prompt_obj, 'content'):
                prompt_text = prompt_obj.content
            elif isinstance(prompt_obj, dict):
                prompt_text = prompt_obj.get('prompt') or prompt_obj.get('content')
            else:
                prompt_text = str(prompt_obj)
            
            # Update cache
            self._prompt_cache[cache_key] = prompt_text
            self._cache_timestamps[cache_key] = datetime.now()
            
            logger.info(f"✅ Fetched prompt from Langfuse: {cache_key} ({len(prompt_text)} chars)")
            return prompt_text
            
        except Exception as e:
            logger.error(f"❌ Failed to fetch prompt from Langfuse: {e}")
            
            # Try to use stale cache if available
            if cache_key in self._prompt_cache:
                logger.warning(f"Using stale cached prompt: {cache_key}")
                return self._prompt_cache[cache_key]
            
            # Fall back to provided fallback
            if fallback:
                logger.warning(f"Using fallback prompt for: {cache_key}")
                return fallback
            
            raise ValueError(f"Failed to get prompt and no fallback available: {e}")
    
    async def pre_fetch_prompt(
        self,
        prompt_name: Optional[str] = None,
        label: Optional[str] = None,
        fallback: Optional[str] = None
    ):
        """
        Pre-fetch prompt to warm up cache.
        
        Args:
            prompt_name: Name of the prompt (defaults to configured name)
            label: Label/version of the prompt (defaults to configured label)
            fallback: Fallback prompt text if Langfuse fails
        """
        try:
            await self.get_prompt(prompt_name, label, fallback)
            logger.info("✅ Prompt pre-fetched successfully")
        except Exception as e:
            logger.error(f"❌ Failed to pre-fetch prompt: {e}")
    
    async def _background_refresh_task(self):
        """Background task to refresh cached prompts."""
        while True:
            try:
                await asyncio.sleep(self.refresh_interval_seconds)
                
                if not self.enabled:
                    continue
                
                # Refresh all cached prompts
                for cache_key in list(self._prompt_cache.keys()):
                    try:
                        prompt_name, label = cache_key.split(":", 1)
                        await self.get_prompt(prompt_name, label)
                        logger.debug(f"Background refresh completed for: {cache_key}")
                    except Exception as e:
                        logger.error(f"Background refresh failed for {cache_key}: {e}")
                        
            except asyncio.CancelledError:
                logger.info("Background refresh task cancelled")
                break
            except Exception as e:
                logger.error(f"Error in background refresh task: {e}")
    
    def start_background_refresh(self):
        """Start the background refresh task."""
        if self._background_task is None and self.enabled:
            self._background_task = asyncio.create_task(self._background_refresh_task())
            logger.info("✅ Background prompt refresh task started")
    
    def stop_background_refresh(self):
        """Stop the background refresh task."""
        if self._background_task:
            self._background_task.cancel()
            self._background_task = None
            logger.info("Background prompt refresh task stopped")
    
    def create_trace(
        self,
        name: str,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ):
        """
        Create a new trace for LLM monitoring.
        
        Args:
            name: Name of the trace
            user_id: User identifier
            session_id: Session identifier
            metadata: Additional metadata
        
        Returns:
            Trace object or None if Langfuse is disabled
        """
        if not self.enabled or not self._client:
            return None
        
        try:
            trace = self._client.trace(
                name=name,
                user_id=user_id,
                session_id=session_id,
                metadata=metadata or {}
            )
            logger.debug(f"Created trace: {name}")
            return trace
        except Exception as e:
            logger.error(f"Failed to create trace: {e}")
            return None
    
    def flush(self):
        """Flush any pending events to Langfuse."""
        if self._client:
            try:
                self._client.flush()
                logger.debug("Langfuse events flushed")
            except Exception as e:
                logger.error(f"Failed to flush Langfuse events: {e}")


# Global singleton instance
langfuse_client = LangfuseClient()


