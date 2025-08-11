Crypto Trading Bot (Binance Testnet)

Quickstart

- Requirements: Python 3.10+, a Binance Testnet API key/secret
- Install deps: see below
- Copy .env.example to .env and fill in your keys
- Run the bot: python main.py

Setup

1. Create a virtualenv (optional) and install packages.
2. Copy .env.example to .env and set:
   - BINANCE_TEST_NET_KEY_API
   - BINANCE_TEST_NET_KEY_API_SECRET
   - SYMBOL (optional, default BTCUSDT)
3. Start the CLI and use menu options.

Notes

- This uses Binance Testnet (no real funds).
- Trade history is saved to trade_history.json next to the script.
- P&L is computed by pairing sequential BUY/SELL trades.

Troubleshooting

- If you see insufficient balance errors, use the testnet faucet or adjust quantity.
- For API errors, verify your keys and that testnet is enabled.
