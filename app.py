from flask import Flask, request, render_template, jsonify
import csv, io, time, smtplib, traceback, json, re, uuid
from email.message import EmailMessage

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50 MB upload limit (adjust if needed)

@app.route("/")
def index():
    # make sure this matches your html filename in templates/
    return render_template("premium_bulk_mailer_ui.html")

@app.route("/ping")
def ping():
    return "Ready"

def parse_emails_from_csv(file_storage):
    # safe read and parse simple one-email-per-line csv
    text = file_storage.read().decode(errors='ignore')
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return lines

def html_to_plain(html: str) -> str:
    # very simple html->text fallback (enough for plain alt)
    # remove scripts/styles
    t = re.sub(r'(?is)<(script|style).*?>.*?(</\1>)', '', html)
    # replace <br> and <p> with newlines
    t = re.sub(r'(?i)<br\s*/?>', '\n', t)
    t = re.sub(r'(?i)</p\s*>', '\n\n', t)
    # remove all other tags
    t = re.sub(r'<[^>]+>', '', t)
    # decode HTML entities basic
    t = t.replace('&nbsp;', ' ').replace('&amp;', '&')
    # collapse multiple newlines/spaces
    t = re.sub(r'\n\s+\n', '\n\n', t)
    t = re.sub(r'[ \t]{2,}', ' ', t)
    return t.strip()

def inject_unsubscribe_footer(html_body, unsubscribe_url, recipient_email):
    footer = ""
    if unsubscribe_url:
        u = unsubscribe_url
        if '{email}' in u:
            u = u.replace('{email}', recipient_email)
        elif '?' not in u:
            u = f"{u}?email={recipient_email}"
        footer = f'<hr/><p style="font-size:12px;color:#666">If you do not wish to receive these emails, <a href="{u}">unsubscribe</a> or reply with "unsubscribe".</p>'
    else:
        footer = f'<hr/><p style="font-size:12px;color:#666">To unsubscribe reply to this email with subject "unsubscribe".</p>'

    if '</body>' in html_body.lower():
        html_body = re.sub(r'(?i)</body>', footer + '</body>', html_body, flags=re.IGNORECASE)
    else:
        html_body = html_body + footer
    return html_body

def build_message(sender, to_email, subject, html_body, plain_text=None, attachment=None, attachment_name=None, unsubscribe_url=None):
    """
    Build EmailMessage with improved headers for deliverability.
    """
    msg = EmailMessage()
    msg['From'] = sender
    msg['To'] = to_email
    msg['Subject'] = subject
    msg['Reply-To'] = sender

    # Message-ID (unique)
    domain = sender.split('@')[-1] if '@' in sender else 'localhost'
    msg['Message-ID'] = f"<{uuid.uuid4()}@{domain}>"

    # List-Unsubscribe header (Gmail shows unsubscribe button)
    if unsubscribe_url:
        msg['List-Unsubscribe'] = f"<{unsubscribe_url}>, <mailto:{sender}?subject=unsubscribe>"
        msg['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'

    # Helpful X headers
    msg['X-Mailer'] = 'Premium Bulk Mailer'
    msg['X-Priority'] = '3'

    # Plain text fallback
    if not plain_text or not plain_text.strip():
        plain_text = html_to_plain(html_body)

    if not plain_text:
        plain_text = "Hello,\n\nPlease view this email in an HTML-capable client."

    msg.set_content(plain_text)
    msg.add_alternative(html_body, subtype='html')

    # Attach if present (limit size)
    if attachment:
        attachment.stream.seek(0)
        data = attachment.read()
        max_attach = 6 * 1024 * 1024  # 6 MB safe default
        if len(data) > max_attach:
            raise ValueError(f"Attachment too large ({len(data)//1024} KB). Consider hosting file and linking instead.")
        msg.add_attachment(data, maintype='application', subtype='octet-stream', filename=attachment_name or attachment.filename)

    return msg

@app.route("/send", methods=['POST'])
def send_email():
    try:
        # required credentials + settings
        sender = request.form.get('sender', '').strip()
        password = request.form.get('password', '').strip()
        subject = request.form.get('subject', 'No subject')
        smtp_host = request.form.get('smtp_host', 'smtp.gmail.com').strip()
        smtp_port_raw = request.form.get('smtp_port', '587')
        try:
            smtp_port = int(smtp_port_raw)
        except:
            smtp_port = 587

        # Accept either 'template' (new UI) or 'message' (old UI)
        template = request.form.get('template')
        message_field = request.form.get('message')
        if template and template.strip():
            html_body = template
        elif message_field and message_field.strip():
            html_body = message_field
        else:
            html_body = request.form.get('body', '<p>Hello</p>')

        # Optional unsubscribe URL (UI can send this). Use mailto fallback if not provided.
        unsubscribe_url = request.form.get('unsubscribe_url')
        if unsubscribe_url:
            # keep it as-is (allow {email} placeholder)
            pass
        else:
            # fallback to mailto unsubscribe (will be used in header/footer)
            unsubscribe_url = f"mailto:{sender}?subject=unsubscribe"

        delay = float(request.form.get('delay', 2))

        # determine recipients
        emails = []
        if 'csv' in request.files and request.files['csv'].filename:
            csv_file = request.files['csv']
            emails = parse_emails_from_csv(csv_file)
            csv_file.stream.seek(0)
        elif request.form.get('emails'):
            raw = request.form.get('emails')
            try:
                emails = json.loads(raw)
                if not isinstance(emails, list):
                    emails = [e.strip() for e in str(raw).splitlines() if e.strip()]
            except:
                emails = [e.strip() for e in str(raw).splitlines() if e.strip()]
        else:
            return jsonify({'message':'No recipients provided','details':[]}), 400

        # optional attachment
        attachment = None
        attachment_name = None
        if 'attachment' in request.files and request.files['attachment'].filename:
            attachment = request.files['attachment']
            attachment_name = attachment.filename

        total = len(emails)
        details = []
        sent_count = 0

        # connect to SMTP
        server = smtplib.SMTP(smtp_host, smtp_port, timeout=30)
        server.ehlo()
        if smtp_port == 587:
            server.starttls()
            server.ehlo()
        server.login(sender, password)  # may raise SMTPAuthenticationError

        for idx, to_email in enumerate(emails):
            try:
                # reset attachment stream before each send if present
                if attachment:
                    attachment.stream.seek(0)

                # personalize template (simple placeholder replace)
                html_personal = html_body.replace('{{email}}', to_email).replace('{{recipient}}', to_email)
                # inject unsubscribe footer
                html_personal = inject_unsubscribe_footer(html_personal, unsubscribe_url, to_email)

                # build and send message
                msg = build_message(sender, to_email, subject, html_personal, attachment=attachment, attachment_name=attachment_name, unsubscribe_url=unsubscribe_url.replace('{email}', to_email) if '{email}' in unsubscribe_url else unsubscribe_url)
                server.send_message(msg)
                details.append({'email': to_email, 'status': 'ok', 'msg': 'sent'})
                sent_count += 1
            except Exception as e:
                details.append({'email': to_email, 'status': 'err', 'msg': str(e)})
            time.sleep(delay)

        server.quit()
        return jsonify({'message':'Completed','sent':sent_count,'total':total,'details':details})
    except Exception as e:
        traceback.print_exc()
        return jsonify({'message':'Server error 500','error': str(e), 'trace': traceback.format_exc()}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
