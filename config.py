"""
Configuration module for Lenovo Chat Support application.
Centralizes all configuration settings for easy management and scalability.
"""

import os
from dotenv import load_dotenv

# Load environment variables
load_dotenv()


class Config:
    """Application configuration class."""

    # API Configuration
    GENAI_API_KEY = os.getenv("GENAI_API_KEY")
    # Keep default on low-latency model; can override via env.
    GENAI_MODEL = os.getenv("GENAI_MODEL", "models/gemma-3-27b-it")
    GENAI_FAST_MODEL = os.getenv("GENAI_FAST_MODEL", GENAI_MODEL)

    # OPENAI CREDENTIALS
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    OPENAI_MODEL = os.getenv("OPENAI_MODEL")
    LABEL_SCAN_OPENAI_KEY = os.getenv("LABEL_SCAN_OPENAI_KEY")

    # Flask Configuration
    FLASK_HOST = os.getenv("FLASK_HOST", "0.0.0.0")
    FLASK_PORT = int(os.getenv("FLASK_PORT", 5000))
    FLASK_DEBUG = os.getenv("FLASK_DEBUG", "True").lower() == "true"

    # CORS Configuration
    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "*")

    # Application Settings
    MAX_QUERY_LENGTH = 1000
    MAX_RESPONSE_LENGTH = 5000

    # Shopify credentials
    SHOPIFY_STORE = os.getenv("SHOPIFY_STORE")
    ACCESS_TOKEN = os.getenv("ACCESS_TOKEN")
    STOREFRONT_ACCESS_TOKEN = os.getenv("STOREFRONT_ACCESS_TOKEN")
    API_VERSION = os.getenv("API_VERSION")

    # Database credentials
    HOST = os.getenv("HOST")
    DATABASE_USER = os.getenv("DATABASE_USER")
    DATABASE_PASSWORD = os.getenv("DATABASE_PASSWORD")
    DATABASE = os.getenv("DATABASE")
    ENCOMPASS_URL = os.getenv("ENCOMPASS_URL")
    USERNAME = os.getenv("USERNAME")
    PASSWORD = os.getenv("PASSwORD")

    BASE_URL = os.getenv("BASE_URL")

    @classmethod
    def validate(cls):
        """Validate required configuration."""
        if not cls.GENAI_API_KEY:
            raise ValueError("GENAI_API_KEY not found in environment variables.")
        return True
