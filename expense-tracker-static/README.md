# Paisa Gela Kuthe? 😂😥

## Run on Windows

1. Install Python 3 if it is not already installed.
2. Open this folder and double-click `run.bat`.
   - If Flask is missing, open a terminal in this folder and run `python -m pip install -r requirements.txt`, then try again.
3. Open `http://127.0.0.1:8000` in your browser.

Do not open `index.html` directly or use a static-file preview server. It is a Flask/Jinja template and needs `app.py` to render its data and shared layout. The Tailwind styles are loaded from a CDN, so an internet connection is required for the styling to appear.

## Configure the finance assistant

The floating **Ask Paisa AI** chat uses Gemini to interpret messages. Your transaction records remain in the local SQLite database; financial calculations and reports are queried locally. The chat message you send is transmitted to Google Gemini for intent extraction.

1. Revoke any Gemini key previously pasted into a chat or shared outside your local `.env` file, then create a replacement in Google AI Studio.
2. Copy `.env.example` to `.env` in this folder.
3. Add the replacement value to `GEMINI_API_KEY` in `.env`. Never paste the key into source code, the browser, or a chat message.
4. Restart the app after saving `.env`.

The chatbot asks for confirmation before adding, editing, or deleting a record. If Gemini is not configured, the rest of the tracker continues to work and the chat will explain the setup issue. This is a local, single-user app with no sign-in; run it only on your own computer.

## Track income and expenses

Use the separate **Add Expense** and **Add Income** forms. Income sources include salary, freelance work, business, investments, gifts, and other. The dashboard shows filtered income, expenses, and net cash flow, and lets you edit, delete, filter, and export each transaction type. Existing expense records remain in `expenses.db`; income records are stored separately in the `incomes` table.
