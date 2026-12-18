# Image-based Part Finder

## Project Overview

This project is an intelligent part finder application that uses AI and computer vision to identify, categorize, and provide detailed information about various industrial parts from images.

The application allows users to:
- Search for parts using uploaded images
- Get detailed product information with high-quality images
- Browse related products
- Track search history

## Features

### Part Search
- **Image Upload**: Upload part images for searching
- **AI Matching**: Utilizes AI algorithms to find matching products
- **Product Information**: Retrieves detailed product data including:
  - Product name
  - Category
  - Product ID
  - Features
  - Technical specifications
  - Pricing information
  - Detailed product images

### Related Products
- Suggests similar or related parts based on the search query
- Provides multiple alternative options for each search

### Search History
- Tracks all past searches performed by the user
- Allows easy access to previously searched items

## Technology Stack

### Backend
- **Framework**: Django (Python)
- **Database**: PostgreSQL
- **AI/ML**: PyTorch, Transformers, LangChain
- **File Storage**: MinIO (S3-compatible object storage)

### Frontend
- **Framework**: Next.js (React)
- **Styling**: Tailwind CSS
- **UI Components**: Custom components with high-quality product card designs

## Project Structure

```
.                                 # Root directory
├── backend/                      # Django backend application
│   ├── search/                   # Search functionality module
│   ├── products/                 # Product management module
│   ├── users/                    # User authentication module
│   └── ...
├── frontend/                     # Next.js frontend application
│   ├── app/                      # Next.js application pages
│   │   ├── search/               # Search-related pages
│   │   ├── products/             # Product display pages
│   │   ├── history/              # Search history pages
│   │   ├── page.tsx              # Home page
│   │   └── layout.tsx            # Application layout
│   ├── components/               # React components
│   │   ├── ProductCard.tsx       # Product display cards
│   │   ├── SearchBar.tsx         # Search interface
│   │   └── ...
│   └── ...
├── Dockerfile                    # Docker configuration
├── docker-compose.yml            # Multi-container Docker setup
└── README.md                     # Project documentation
```

## Getting Started

### Prerequisites
- Docker and Docker Compose
- Node.js (18+) and npm (for frontend development if not using Docker)
- Python (3.8+) and pip (for backend development if not using Docker)

### Installation

#### Option 1: Using Docker (Recommended)
1. Clone the repository:
   ```bash
   git clone <repository-url>
   cd grp_partfinder
   ```

2. Start the application:
   ```bash
   docker-compose up --build
   ```

3. Access the application:
   - Frontend: http://localhost:3000
   - Backend API: http://localhost:8000

#### Option 2: Local Development

**Backend Setup**
```bash
cd backend
source venv/bin/activate  # Create virtual environment if needed
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

**Frontend Setup**
```bash
cd frontend
npm install
npm run dev
```

## Usage

1. **Search for a Part**:
   - Go to the search page
   - Upload a part image
   - Click the search button

2. **View Results**:
   - Browse the list of matching products
   - Click on any product to view detailed information

3. **Explore Related Products**:
   - Each product page shows related items
   - Click to view alternative options

4. **Check History**:
   - Visit the history page to see all past searches

## API Endpoints

### Authentication
- `POST /api/auth/register/`: Register a new user
- `POST /api/auth/login/`: User login
- `POST /api/auth/logout/`: User logout

### Search
- `POST /api/search/`: Search for products using image

### Products
- `GET /api/products/`: List all products
- `GET /api/products/{id}/`: Get product details

### History
- `GET /api/history/`: Get user's search history
- `GET /api/history/{id}/`: Get specific history item

## AI Models

The application uses the following AI models:
- **Image Processing**: PyTorch
- **Search/Matching**: Transformers-based models
- **Reasoning**: LangChain

## License

This project is licensed under the terms of the MIT license.
