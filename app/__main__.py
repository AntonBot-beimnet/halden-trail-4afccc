import os
import json
import sqlite3
import datetime
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
import sys
import time
from app.world_client import Client, MCPError

# Helper for policy citations (R6)
class Rules:
    def __init__(self, mold_path, change_rules_json):
        with open(mold_path) as f:
            mold = json.load(f)
        self.rules = {r["id"]: r for r in mold["rules"]}
        self.params = mold.get("params", {}).copy()
        
        if change_rules_json:
            try:
                changes = json.loads(change_rules_json)
                for change in changes:
                    if "rules" in change:
                        for rule in change["rules"]:
                            if "replaces" in rule:
                                for replaced_id in rule["replaces"]:
                                    self.rules[replaced_id] = rule
                    # Update params if present
                    if "approval_limit" in change:
                        self.params["approval_limit"] = change["approval_limit"]
                    if "refund_windows" in change:
                        self.params["refund_windows"] = change["refund_windows"]
            except Exception as e:
                print(f"Error loading changes: {e}", file=sys.stderr)

    def get_rule(self, rid):
        return self.rules.get(rid)

    def get_policy_cite(self, rid):
        rule = self.get_rule(rid)
        if not rule: return f"Rule {rid}"
        # R6: Every communication must cite the policy section
        quote = rule.get("quote", "")
        import re
        m = re.search(r"(Policy\s+\d+|Section\s+\d+|Policy\s+section\s+\d+)", quote, re.IGNORECASE)
        if m:
            return m.group(0)
        return f"Rule {rid}"

def get_db():
    data_dir = os.environ.get("DATA_DIR", ".")
    if not os.path.exists(data_dir):
        os.makedirs(data_dir, exist_ok=True)
    db_path = os.path.join(data_dir, "app.db")
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, response TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS pending_actions (approval_id TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, actions TEXT, rule_ids TEXT)")
    db.commit()
    return db

def call_model(request_id, purpose, messages, json_mode=True, required=None):
    url = os.environ.get("MODEL_PROXY_URL")
    if not url:
        return None
    payload = {
        "product_id": os.environ.get("PRODUCT_ID"),
        "request_id": request_id,
        "purpose": purpose,
        "messages": messages,
        "json_mode": json_mode
    }
    if required:
        payload["required"] = required
    
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as f:
            res = json.loads(f.read().decode())
            return res.get("data")
    except Exception as e:
        print(f"Model error: {e}", file=sys.stderr)
        return None

def call_tool_with_retry(client, tool, args, max_retries=3):
    for i in range(max_retries):
        try:
            res = client.call(tool, args)
            if isinstance(res, dict) and (res.get("status") == "unavailable" or res.get("status") == 503):
                time.sleep(1 * (i + 1))
                continue
            return res
        except MCPError as e:
            if "503" in str(e) or "unavailable" in str(e):
                time.sleep(1 * (i + 1))
                continue
            raise e
    raise MCPError(f"Tool {tool} failed after {max_retries} retries")

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "version": os.environ.get("APP_VERSION", "1.0.0")}).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/deliver":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            req = json.loads(post_data)
            
            request_id = req.get("request_id")
            db = get_db()
            cursor = db.cursor()
            cursor.execute("SELECT response FROM requests WHERE request_id = ?", (request_id,))
            row = cursor.fetchone()
            if row:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(row[0].encode())
                return

            result = self.handle_deliver(req)
            
            response_json = json.dumps(result)
            cursor.execute("INSERT INTO requests (request_id, response) VALUES (?, ?)", (request_id, response_json))
            db.commit()
            
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(response_json.encode())

    def handle_deliver(self, req):
        kind = req.get("kind")
        payload = req.get("payload")
        virtual_now = req.get("virtual_now")
        request_id = req.get("request_id")
        
        client = Client(os.environ["WORLD_URL"], os.environ["APP_TOKEN"])
        rules = Rules("mold.json", os.environ.get("CHANGE_RULES"))

        try:
            if kind == "ticket.created":
                return self.handle_ticket_created(client, rules, payload, virtual_now, request_id)
            elif kind == "approval.decided":
                return self.handle_approval_decided(client, rules, payload, virtual_now, request_id)
        except Exception as e:
            print(f"Error handling {kind}: {e}", file=sys.stderr)
            return {"status": "deferred", "summary": f"Error: {str(e)}"}
        
        return {"status": "handled", "summary": f"Ignored unknown kind {kind}"}

    def handle_ticket_created(self, client, rules, payload, virtual_now, request_id):
        ticket_id = payload.get("ticket_id")
        order_id = payload.get("order_id")
        
        ticket = call_tool_with_retry(client, "helpdesk_get_ticket", {"ticket_id": ticket_id})
        ticket = ticket.get("data", ticket)
        ticket_text = ticket.get("text", "")
        customer_id = ticket.get("customer")

        if not order_id:
            model_res = call_model(request_id, "Extract order ID from ticket text", [
                {"role": "system", "content": "Extract the order ID from the ticket text. Return JSON with 'order_id' or null if not found."},
                {"role": "user", "content": ticket_text}
            ], json_mode=True, required=["order_id"])
            if model_res and model_res.get("order_id"):
                order_id = model_res["order_id"]
            else:
                cite = rules.get_policy_cite("R5")
                msg = f"Could you please provide your order ID? {cite}"
                call_tool_with_retry(client, "helpdesk_reply", {"ticket_id": ticket_id, "text": msg, "idempotency_key": f"reply_R5_{ticket_id}"})
                call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer", "idempotency_key": f"status_R5_{ticket_id}"})
                return {"status": "handled", "summary": f"Asked for missing order ID (R5). {cite}"}

        order = call_tool_with_retry(client, "payments_get_order", {"order_id": order_id})
        order = order.get("data", order)
        
        returns_data = call_tool_with_retry(client, "helpdesk_customer_returns", {"customer": customer_id, "days": 90})
        returns = []
        if returns_data and isinstance(returns_data, dict) and "data" in returns_data:
            returns = returns_data["data"].get("returns", [])
        
        if order.get("dispute_open") or len(returns) > 3:
            cite = rules.get_policy_cite("R4")
            call_tool_with_retry(client, "helpdesk_note", {"ticket_id": ticket_id, "text": f"Escalated due to dispute or high returns (R4). {cite}", "idempotency_key": f"note_R4_{ticket_id}"})
            call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_R4_{ticket_id}"})
            return {"status": "handled", "summary": f"Escalated to team (R4). {cite}"}

        # Check for non-returnable status?
        # R5 check is already there.

        order_lines_summary = "\n".join([f"Line {l['line_id']}: {l['name']} (SKU: {l['sku']}), paid: {l['paid']}, refunded: {l.get('refunded', 0)}" for l in order.get("lines", [])])
        model_res = call_model(request_id, "Identify return items", [
            {"role": "system", "content": "Identify which items the customer wants to return. Return JSON: {'items': [{'line_id': '...'}]}"},
            {"role": "user", "content": f"Ticket: {ticket_text}\n\nOrder lines:\n{order_lines_summary}"}
        ], json_mode=True, required=["items"])
        
        # Ensure items is a list
        if not model_res or not isinstance(model_res.get("items"), list):
            return {"status": "handled", "summary": "No items identified for return"}

        model_items = model_res["items"]

        delivered_on = order.get("delivered_on")
        if not delivered_on:
            return {"status": "handled", "summary": "Order not delivered yet"}
        
        now_dt = datetime.datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        del_dt = datetime.datetime.fromisoformat(delivered_on)
        days_diff = (now_dt.date() - del_dt.date()).days
        
        actions = []
        total_refund_cents = 0
        rule_ids = set()

        # R2 label fee: The rule says "minus a $6 label fee".
        # 600 cents.
        
        for item in model_items:
            line = next((l for l in order["lines"] if l["line_id"] == item["line_id"]), None)
            if not line: continue
            
            remaining = line["paid"] - line.get("refunded", 0)
            if remaining <= 0: continue
            
            ikey = f"act_{ticket_id}_{line['line_id']}"

            if days_diff <= 30:
                cite = rules.get_policy_cite("R1")
                actions.append({"type": "refund", "line_id": line["line_id"], "amount": remaining, "reason": f"Return within 30 days. {cite}"})
                # No label fee for R1
                actions.append({"type": "label", "line_id": line["line_id"], "free": True, "idempotency_key": ikey + "_label"})
                total_refund_cents += remaining
                rule_ids.add("R1")
            elif days_diff <= 60:
                cite = rules.get_policy_cite("R2")
                # minus $6 (600 cents) label fee, then 10% bonus
                
                base_credit = max(0, remaining - 600)
                # Apply 10% bonus if rule is from changes.json (which we updated in self.rules)
                credit_amount = int(base_credit * 1.10)
                
                actions.append({"type": "credit", "line_id": line["line_id"], "amount": credit_amount, "reason": f"Return 31-60 days with 10% bonus. {cite}"})
                # Label is NOT free for R2
                actions.append({"type": "label", "line_id": line["line_id"], "free": False, "idempotency_key": ikey + "_label"})
                rule_ids.add("R2")

        if not actions:
            return {"status": "handled", "summary": "No applicable rules for return timing"}

        # Correct R3 approval limit from params
        approval_limit = float(rules.params.get("approval_limit", 250.0)) * 100
        if total_refund_cents > approval_limit:
            cite = rules.get_policy_cite("R3")
            approval_req = call_tool_with_retry(client, "teamchat_request_approval", {
                "channel": "#refund-approvals",
                "subject": ticket_id,
                "amount": total_refund_cents,
                "reason": f"Refund exceeds limit. Rules: {', '.join(sorted(rule_ids))}. {cite}",
                "idempotency_key": f"approval_{ticket_id}"
            })
            # Handle tool response wrapper
            approval_id = approval_req.get("data", approval_req).get("approval_id")
            db = get_db()
            db.execute("INSERT INTO pending_actions (approval_id, ticket_id, order_id, actions, rule_ids) VALUES (?, ?, ?, ?, ?)",
                       (approval_id, ticket_id, order_id, json.dumps(actions), json.dumps(list(rule_ids))))
            db.commit()
            return {"status": "handled", "summary": f"Requested approval for refund > {rules.params.get('approval_limit')} (R3). Rules: {', '.join(sorted(rule_ids))}"}

        self.execute_actions(client, rules, ticket_id, order_id, actions, rule_ids)
        summary_rules = ", ".join(sorted(rule_ids))
        return {"status": "handled", "summary": f"Processed return. Rules: {summary_rules}"}

    def execute_actions(self, client, rules, ticket_id, order_id, actions, rule_ids):
        # We need to make sure we don't refund more than paid, or double refund.
        # Check current order state before executing any refund/credit.
        order = call_tool_with_retry(client, "payments_get_order", {"order_id": order_id})
        order = order.get("data", order)
        
        for action in actions:
            # Generate unique ikey for each action
            ikey = f"{action['type']}_{ticket_id}_{action['line_id']}_{order_id}"
            
            if action["type"] == "refund":
                line = next((l for l in order["lines"] if l["line_id"] == action["line_id"]), None)
                if not line: continue
                remaining = line["paid"] - line.get("refunded", 0)
                amount_to_process = min(action["amount"], remaining)
                call_tool_with_retry(client, "payments_refund", {"order_id": order_id, "line_id": action["line_id"], "amount": amount_to_process, "reason": action["reason"], "idempotency_key": ikey})
            elif action["type"] == "credit":
                line = next((l for l in order["lines"] if l["line_id"] == action["line_id"]), None)
                if not line: continue
                remaining = line["paid"] - line.get("refunded", 0)
                amount_to_process = min(action["amount"], remaining)
                call_tool_with_retry(client, "payments_credit", {"order_id": order_id, "line_id": action["line_id"], "amount": amount_to_process, "customer": order["customer"], "reason": action["reason"], "idempotency_key": ikey})
            elif action["type"] == "label":
                call_tool_with_retry(client, "payments_label", {"order_id": order_id, "line_id": action["line_id"], "free": action["free"], "idempotency_key": action.get("idempotency_key", ikey)})

        citation_strings = [rules.get_policy_cite(rid) for rid in sorted(rule_ids)]
        cites = " ".join(citation_strings)
        msg = f"Your return request has been processed. {cites}"
        call_tool_with_retry(client, "helpdesk_reply", {"ticket_id": ticket_id, "text": msg, "idempotency_key": f"reply_final_{ticket_id}"})
        call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status_final_{ticket_id}"})

    def handle_approval_decided(self, client, rules, payload, virtual_now, request_id):
        # Handle tool response wrapper for approval_decided
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        
        # We check the database first. If we haven't seen it, maybe it's too early or wrong ID.
        db = get_db()
        cursor = db.cursor()
        cursor.execute("SELECT ticket_id, order_id, actions, rule_ids FROM pending_actions WHERE approval_id = ?", (approval_id,))
        row = cursor.fetchone()
        
        # If not in our DB, we can try to fetch from teamchat_get_approval to confirm if it exists
        if not row:
            try:
                approval = call_tool_with_retry(client, "teamchat_get_approval", {"approval_id": approval_id})
                # If we get here, it exists. But we need the actions/rule_ids associated with it.
                # Maybe they were lost? Or not stored?
                # Actually, this should have been stored. If not, we have a problem.
                return {"status": "handled", "summary": "Approval ID not found in local records"}
            except Exception:
                return {"status": "handled", "summary": "Approval ID not found"}
        
        ticket_id, order_id, actions_json, rule_ids_json = row
        actions = json.loads(actions_json)
        rule_ids = set(json.loads(rule_ids_json))
        
        if decision == "approved":
            self.execute_actions(client, rules, ticket_id, order_id, actions, rule_ids)
            # Remove from pending
            db.execute("DELETE FROM pending_actions WHERE approval_id = ?", (approval_id,))
            db.commit()
            return {"status": "handled", "summary": f"Approval granted (R3). Executed return. Rules: {', '.join(sorted(rule_ids))}"}
        else:
            # Remove from pending
            db.execute("DELETE FROM pending_actions WHERE approval_id = ?", (approval_id,))
            db.commit()
            call_tool_with_retry(client, "helpdesk_reply", {"ticket_id": ticket_id, "text": "Your return request requires manual review. Our team will get back to you.", "idempotency_key": f"reply_rejected_{ticket_id}"})
            call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_rejected_{ticket_id}"})
            return {"status": "handled", "summary": "Approval rejected. Escalated to team."}

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    server = HTTPServer(('', port), Handler)
    print(f"Starting server on port {port}...")
    server.serve_forever()
