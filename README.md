# SOLOMON

**SOLOMON is a local AI-powered personal assistant designed to help users interact with information, process documents, and automate productivity tasks.**

The project combines a Python-based backend, document intelligence capabilities, Excel automation tools, and a Flutter frontend into a modular assistant architecture.

## Key Features

### 1. AI Assistant
- Conversational interaction with an AI model.
- Backend API for processing user requests.
- Modular architecture designed to support additional tools and capabilities.

### 2. Document Intelligence
- Document ingestion and processing.
- Support for PDF, DOCX, PPTX, and XLSX files.
- Document parsing and text normalization.
- Structured document context generation.
- Document storage and database integration.

### 3. Excel Automation
- Programmatic Excel workbook generation.
- Automated spreadsheet design and formatting.
- Chart generation.
- Workbook validation.
- Dedicated Excel tools for structured spreadsheet operations.

### 4. User Interface
- Flutter-based frontend.
- Document management interface.
- Integration with backend APIs.

## Technology Stack

| Component | Technology |
|---|---|
| Backend | Python, FastAPI |
| Database | PostgreSQL |
| Frontend | Flutter, Dart |
| Document Processing | Python document-processing libraries |
| Spreadsheet Automation | Python, openpyxl |
| API Architecture | REST API |

## Architecture

SOLOMON follows a modular architecture:

- **Frontend:** Handles user interaction and communicates with the backend.
- **Backend API:** Processes requests and coordinates application services.
- **Document Engine:** Handles document ingestion, parsing, normalization, and context preparation.
- **Excel Engine:** Provides spreadsheet generation, formatting, charting, and validation tools.
- **Database:** Stores application and document-related data.

## Project Goals

The long-term goal of SOLOMON is to develop a modular personal AI assistant capable of handling everyday productivity tasks, understanding user-provided information, and interacting with external tools through a unified interface.

The architecture is designed to evolve as new models, tools, and services are integrated.
