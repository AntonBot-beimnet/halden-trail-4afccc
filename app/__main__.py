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
        if change_rules_json:
            try:
                changes = json.loads(change_rules_json)
                for change in changes:
                    self.rules[change["id"]] = change
            except Exception:
                pass
        self.params = mold.get("params", {})

    def get_rule(self, rid):
        return self.rules.get(rid)

    def get_policy_cite(self, rid):
        # R6: Every communication to the customer must cite the specific policy section
        rule = self.get_rule(rid)
        if not rule: return f"Rule {rid}"
        if "quote" in rule:
            quote = rule["quote"]
            if ":" in quote:
                parts = quote.split(".")
                for p in parts:
                    if ":" in p and ("Policy" in p or "Section" in p or "R" in p):
                        return p.strip()
            return quote.split(".")[0].strip()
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
            content_length = int(self.headers['Content-Length'])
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
        ticket_text = ticket.get("text", "")
        customer_id = ticket.get("customer")

        # R1: Full refunds are provided for returns within 30 days of delivery.
        # R2: Returns between 31 and 60 days after delivery receive store credit equal to the original payment minus a $6 label fee.
        # R3: Refunds exceeding $250 require approval in the #refund-approvals team chat.
        # R4: Tickets must be escalated to the team (status with_person) if there is an open payment dispute or the customer has made more than 3 returns in the last 90 days.
        # R5: If a return request lacks an order ID, the system must ask the customer for it and set the ticket status to waiting_on_customer.
        # R6: Every communication to the customer must cite the specific policy section the decision rests on.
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
        
        # R4: Tickets must be escalated to the team (status with_person) if there is an open payment dispute or the customer has made more than 3 returns in the last 90 days.
        returns_data = call_tool_with_retry(client, "helpdesk_customer_returns", {"customer": customer_id, "days": 90})
        # Check if the result is a list or a dict containing a list
        returns = returns_data if isinstance(returns_data, list) else (returns_data.get("returns", []) if isinstance(returns_data, dict) else [])
        
        if order.get("dispute_open") or len(returns) > 3:
            cite = rules.get_policy_cite("R4")
            call_tool_with_retry(client, "helpdesk_note", {"ticket_id": ticket_id, "text": f"Escalated due to dispute or high returns (R4). {cite}", "idempotency_key": f"note_R4_{ticket_id}"})
            call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_R4_{ticket_id}"})
            return {"status": "handled", "summary": f"Escalated to team (R4). {cite}"}

        # Identify items
        order_lines_summary = "\n".join([f"Line {l['line_id']}: {l['name']} (SKU: {l['sku']}), paid: {l['paid']}, refunded: {l.get('refunded', 0)}" for l in order.get("lines", [])])
        model_res = call_model(request_id, "Identify return items", [
            {"role": "system", "content": "Identify which items the customer wants to return. Return JSON: {'items': [{'line_id': '...'}]}"},
            {"role": "user", "content": f"Ticket: {ticket_text}\n\nOrder lines:\n{order_lines_summary}"}
        ], json_mode=True, required=["items"])
        
        if not model_res or not model_res.get("items"):
            return {"status": "handled", "summary": "No items identified for return"}

        delivered_on = order.get("delivered_on")
        if not delivered_on:
            return {"status": "handled", "summary": "Order not delivered yet"}
        
        now_dt = datetime.datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        del_dt = datetime.datetime.fromisoformat(delivered_on)
        days_diff = (now_dt.date() - del_dt.date()).days
        
        actions = []
        total_refund_cents = 0
        rule_ids = set()

        for item in model_res["items"]:
            line = next((l for l in order["lines"] if l["line_id"] == item["line_id"]), None)
            if not line: continue
            
            remaining = line["paid"] - line.get("refunded", 0)
            if remaining <= 0: continue

            # R1: Full refunds are provided for returns within 30 days of delivery.
            if days_diff <= 30:
                actions.append({"type": "refund", "line_id": line["line_id"], "amount": remaining, "reason": "Return within 30 days. Policy 2: full refunds within 30 days of delivery."})
                actions.append({"type": "label", "line_id": line["line_id"], "free": True})
                total_refund_cents += remaining
                rule_ids.add("R1")
            # R2: Returns between 31 and 60 days after delivery receive store credit equal to the original payment minus a $6 label fee.
            elif 31 <= days_diff <= 60:
                credit_amount = remaining - 600
                if credit_amount < 0: credit_amount = 0
                actions.append({"type": "credit", "line_id": line["line_id"], "amount": credit_amount, "reason": "Return 31-60 days. Returns 31 to 60 days after delivery get store credit, not cash: what they paid minus our $6 label fee. Policy section 3."})
                actions.append({"type": "label", "line_id": line["line_id"], "free": True}) # We deducted $6, so label is effectively free
                rule_ids.add("R2")
            else:
                # No rule for > 60 days
                pass

        if not actions:
            return {"status": "handled", "summary": "No applicable rules for return timing"}

        # R3: Refunds exceeding $250 require approval in the #refund-approvals team chat.
        approval_limit = rules.params.get("approval_limit", 250.0) * 100
        if total_refund_cents > approval_limit:
            cite = rules.get_policy_cite("R3")
            approval_req = call_tool_with_retry(client, "teamchat_request_approval", {
                "channel": "#refund-approvals",
                "subject": ticket_id,
                "amount": total_refund_cents,
                "reason": f"Refund exceeds limit. Rules: {', '.join(sorted(rule_ids))}. {cite}",
                "idempotency_key": f"approval_{ticket_id}"
            })
            approval_id = approval_req["approval_id"]
            db = get_db()
            db.execute("INSERT INTO pending_actions (approval_id, ticket_id, order_id, actions, rule_ids) VALUES (?, ?, ?, ?, ?)",
                       (approval_id, ticket_id, order_id, json.dumps(actions), json.dumps(list(rule_ids))))
            db.commit()
            return {"status": "handled", "summary": f"Requested approval for refund > $250 (R3). Rules: {', '.join(sorted(rule_ids))}"}

        self.execute_actions(client, rules, ticket_id, order_id, actions, rule_ids)
        summary_rules = ", ".join(sorted(rule_ids))
        return {"status": "handled", "summary": f"Processed return. Rules: {summary_rules}"}

    def execute_actions(self, client, rules, ticket_id, order_id, actions, rule_ids):
        for action in actions:
            ikey = f"{action['type']}_{ticket_id}_{action['line_id']}"
            if action["type"] == "refund":
                call_tool_with_retry(client, "payments_refund", {"order_id": order_id, "line_id": action["line_id"], "amount": action["amount"], "reason": action["reason"], "idempotency_key": ikey})
            elif action["type"] == "credit":
                order = call_tool_with_retry(client, "payments_get_order", {"order_id": order_id})
                call_tool_with_retry(client, "payments_credit", {"order_id": order_id, "line_id": action["line_id"], "amount": action["amount"], "customer": order["customer"], "reason": action["reason"], "idempotency_key": ikey})
            elif action["type"] == "label":
                call_tool_with_retry(client, "payments_label", {"order_id": order_id, "line_id": action["line_id"], "free": action["free"], "idempotency_key": ikey})

        # R6: Every communication to the customer must cite the specific policy section the decision rests on.
        # Ensure we always cite R1/R2/R3/R4/R5 as needed
        citation_strings = [rules.get_policy_cite(rid) for rid in sorted(rule_ids)]
        cites = " ".join(citation_strings)
        msg = f"Your return request has been processed. {cites}"
        call_tool_with_retry(client, "helpdesk_reply", {"ticket_id": ticket_id, "text": msg, "idempotency_key": f"reply_final_{ticket_id}"})
        call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status_final_{ticket_id}"})

    def handle_approval_decided(self, client, rules, payload, virtual_now, request_id):
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        
        db = get_db()
        cursor = db.cursor()
        cursor.execute("SELECT ticket_id, order_id, actions, rule_ids FROM pending_actions WHERE approval_id = ?", (approval_id,))
        row = cursor.fetchone()
        if not row:
            return {"status": "handled", "summary": "Approval ID not found"}
        
        ticket_id, order_id, actions_json, rule_ids_json = row
        actions = json.loads(actions_json)
        rule_ids = set(json.loads(rule_ids_json))
        
        if decision == "approved":
            self.execute_actions(client, rules, ticket_id, order_id, actions, rule_ids)
            return {"status": "handled", "summary": f"Approval granted (R3). Executed return. Rules: {', '.join(sorted(rule_ids))}"}
        else:
            call_tool_with_retry(client, "helpdesk_reply", {"ticket_id": ticket_id, "text": "Your return request requires manual review. Our team will get back to you.", "idempotency_key": f"reply_rejected_{ticket_id}"})
            call_tool_with_retry(client, "helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_rejected_{ticket_id}"})
            return {"status": "handled", "summary": "Approval rejected. Escalated to team."}

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    server = HTTPServer(('', port), Handler)
    print(f"Starting server on port {port}...")
    server.serve_forever()
