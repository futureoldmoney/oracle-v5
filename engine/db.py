"""
Database Operations v5
=======================
All Supabase reads and writes in one file.
No scattered .table() calls across 10 files.

Tables used:
  heartbeats_v2 — bot health monitoring
  paper_trades / live_trades — every trade decision
  paper_settled / live_settled — settled trades with P&L
  bot_config — tunable parameters (single row, id=1)
  bot_control — mode switching (key-value)
  chainlink_windows — 5-min window price data
"""

import time
import logging
from typing import Optional, Dict, List
from datetime import datetime, timezone

logger = logging.getLogger("oracle.db")


class DatabaseOps:
    """All Supabase operations."""

    def __init__(self, supabase_client):
        self._sb = supabase_client

    # ── CONFIG ────────────────────────────────────────────

    async def load_config(self) -> Optional[Dict]:
        """Load bot_config row id=1. Returns None on failure."""
        try:
            resp = self._sb.table("bot_config").select("*").eq("id", 1).limit(1).execute()
            if resp.data:
                return resp.data[0]
        except Exception as e:
            logger.warning(f"Config load failed: {e}")
        return None

    async def update_config(self, key: str, value) -> bool:
        """Update a single config key."""
        try:
            self._sb.table("bot_config").update(
                {key: value, "updated_at": datetime.now(timezone.utc).isoformat()}
            ).eq("id", 1).execute()
            return True
        except Exception as e:
            logger.error(f"Config update failed: {e}")
            return False

    # ── MODE CONTROL ──────────────────────────────────────

    async def set_mode(self, mode: str) -> bool:
        """Set bot mode in bot_control table."""
        try:
            self._sb.table("bot_control").upsert(
                {"key": "mode", "value": mode.lower(),
                 "updated_at": datetime.now(timezone.utc).isoformat()},
                on_conflict="key"
            ).execute()
            return True
        except Exception as e:
            logger.error(f"Mode set failed: {e}")
            return False

    # ── HEARTBEAT ─────────────────────────────────────────

    async def write_heartbeat(self, mode: str, balance: float, cycle_count: int):
        """Write heartbeat row."""
        try:
            self._sb.table("heartbeats_v2").insert({
                "bot_mode": mode,
                "balance_usdc": round(balance, 2),
                "status": "ALIVE",
                "trades_today": 0,
                "active_orders": 0,
                "pending_settlements": 0,
            }).execute()
        except Exception as e:
            logger.debug(f"Heartbeat write failed: {e}")

    # ── TRADE LOGGING ─────────────────────────────────────

    async def log_evaluation(self, decision, market: Dict, mode: str):
        """Log every evaluation (trade or skip) to paper_trades or live_trades."""
        if not decision.should_trade:
            return  # Only log trades, not skips (saves DB writes)

        table = "paper_trades" if mode == "paper" else "live_trades"
        try:
            row = {
                "market_id": market.get("condition_id", ""),
                "market_slug": f"btc-updown-5m-{market.get('window_ts', 0)}",
                "market_question": market.get("question", ""),
                "token_id": market.get("yes_token_id") if decision.side == "YES"
                            else market.get("no_token_id"),
                "window_start_ts": market.get("window_ts"),
                "seconds_remaining": decision.seconds_remaining,
                "decision": "PAPER" if mode == "paper" else "LIVE",
                "implied_direction": decision.direction,
                "side": decision.side,
                "chainlink_price": round(decision.chainlink_price, 2),
                "btc_open_price": round(decision.window_open_price, 2),
                "oracle_confidence": round(decision.confidence, 4),
                "edge_bps": int(decision.edge_pct * 100),
                "hypothetical_price": round(decision.fill_price, 4),
                "hypothetical_size_usdc": round(decision.size_usd, 2),
                "simulated_fill_price": round(decision.fill_price, 4),
                "fair_value_at_trade": round(decision.confidence, 4),
                "edge_at_fill": round(decision.edge_pct, 2),
                "taker_fee_estimate": round(decision.fill_price * 0.0156, 4),
                "execution_mode": decision.execution_mode,
                "coinbase_price": round(decision.coinbase_price, 2) if decision.coinbase_price else None,
                "ltp_velocity_30s": round(decision.tick_velocity, 6) if decision.tick_velocity else None,
                "sentiment_adjustment": round(decision.sentiment_adjustment, 4),
                "size_pct": round(decision.size_pct, 4),
                "engine_version": "5.0.0",
            }
            self._sb.table(table).insert(row).execute()
        except Exception as e:
            logger.error(f"Trade log failed: {e}")

    async def log_trade(self, decision, market: Dict, result, mode: str):
        """Log execution result (fill details)."""
        # Already logged in log_evaluation. Could add fill details here.
        pass

    # ── SETTLEMENT ────────────────────────────────────────

    async def check_settlements(self, mode: str) -> List[Dict]:
        """Find unsettled trades whose markets have resolved."""
        table = "paper_trades" if mode == "paper" else "live_trades"
        try:
            resp = self._sb.table(table).select(
                "id, side, hypothetical_price, hypothetical_size_usdc, "
                "market_id, window_start_ts, resolved_outcome"
            ).is_("settled_at", "null").not_.is_(
                "decision", "SKIP"
            ).limit(20).execute()

            unsettled = []
            for row in (resp.data or []):
                if row.get("resolved_outcome"):
                    unsettled.append({
                        "id": row["id"],
                        "side": row["side"],
                        "outcome": row["resolved_outcome"],
                        "fill_price": float(row.get("hypothetical_price", 0.50)),
                        "size_usd": float(row.get("hypothetical_size_usdc", 0)),
                    })
            return unsettled
        except Exception as e:
            logger.debug(f"Settlement check failed: {e}")
            return []

    async def settle_trade(self, trade_id: str, result: Dict, pnl: Dict, mode: str):
        """Mark a trade as settled with P&L."""
        table = "paper_trades" if mode == "paper" else "live_trades"
        settled_table = "paper_settled" if mode == "paper" else "live_settled"
        try:
            now = datetime.now(timezone.utc).isoformat()
            self._sb.table(table).update({
                "won": result["won"],
                "pnl_usdc": pnl["net_pnl"],
                "settled_at": now,
            }).eq("id", trade_id).execute()

            # Copy to settled table
            original = self._sb.table(table).select("*").eq("id", trade_id).limit(1).execute()
            if original.data:
                row = original.data[0]
                row.pop("id", None)
                self._sb.table(settled_table).insert(row).execute()
        except Exception as e:
            logger.error(f"Settlement write failed: {e}")

    # ── WALLET BALANCE ────────────────────────────────────

    async def sync_wallet_balance(self, clob_client) -> Optional[float]:
        """Read USDC balance from wallet via CLOB client."""
        try:
            # Try py-clob-client's get_balance if available
            if hasattr(clob_client, 'get_balance'):
                bal = clob_client.get_balance()
                if bal is not None:
                    return float(bal)

            # Fallback: read from Polygon directly
            from web3 import Web3
            rpc = os.environ.get("POLYGON_RPC_URL", "")
            funder = os.environ.get("POLYMARKET_FUNDER_ADDRESS", "")
            if rpc and funder:
                w3 = Web3(Web3.HTTPProvider(rpc))
                USDC = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
                abi = [{"constant": True, "inputs": [{"name": "owner", "type": "address"}],
                        "name": "balanceOf", "outputs": [{"name": "", "type": "uint256"}],
                        "type": "function"}]
                contract = w3.eth.contract(address=Web3.to_checksum_address(USDC), abi=abi)
                bal = contract.functions.balanceOf(
                    Web3.to_checksum_address(funder)).call()
                return bal / 1e6  # USDC has 6 decimals
        except Exception as e:
            logger.debug(f"Balance sync failed: {e}")
        return None

    # ── STATUS QUERIES ────────────────────────────────────

    async def get_recent_trades(self, mode: str, limit: int = 10) -> List[Dict]:
        """Get recent trades for !trades command."""
        table = "paper_trades" if mode == "paper" else "live_trades"
        try:
            resp = self._sb.table(table).select("*").not_.is_(
                "decision", "SKIP"
            ).order("created_at", desc=True).limit(limit).execute()
            return resp.data or []
        except Exception:
            return []

    async def get_pnl_summary(self, mode: str) -> Dict:
        """Get P&L summary for !pnl command."""
        table = "paper_settled" if mode == "paper" else "live_settled"
        try:
            resp = self._sb.table(table).select(
                "won, pnl_usdc").not_.is_("won", "null").execute()
            trades = resp.data or []
            if not trades:
                return {"total_trades": 0, "wins": 0, "losses": 0,
                        "total_pnl": 0, "win_rate": 0}
            wins = sum(1 for t in trades if t.get("won"))
            total_pnl = sum(float(t.get("pnl_usdc", 0)) for t in trades)
            return {
                "total_trades": len(trades),
                "wins": wins,
                "losses": len(trades) - wins,
                "total_pnl": round(total_pnl, 2),
                "win_rate": round(wins / len(trades) * 100, 1),
            }
        except Exception:
            return {"total_trades": 0, "wins": 0, "losses": 0,
                    "total_pnl": 0, "win_rate": 0}


# Need os for the wallet balance fallback
import os
