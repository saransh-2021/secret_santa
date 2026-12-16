/**
 * Zero-Knowledge Secret Santa — Free Google Apps Script HTTPS Mail Relay
 *
 * Setup (2 minutes):
 * 1. Open https://script.google.com -> New Project -> paste this file into Code.gs.
 * 2. In Project Settings (gear icon) -> Script Properties -> Add Property:
 *      Property: WEBHOOK_SECRET
 *      Value:    <same secret as GOOGLE_SCRIPT_SECRET in your Render .env>
 * 3. Click Deploy -> New deployment -> Select type: Web app:
 *      Execute as: Me
 *      Who has access: Anyone
 * 4. Copy the Web app URL (https://script.google.com/macros/s/.../exec)
 *    into GOOGLE_SCRIPT_WEBHOOK_URL in your Render environment variables.
 */

function constantTimeEquals_(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  var diff = 0;
  for (var i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function jsonResponse_(payload) {
  return ContentService
    .createTextOutput(JSON.stringify(payload))
    .setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  try {
    var expectedSecret = PropertiesService
      .getScriptProperties()
      .getProperty("WEBHOOK_SECRET");
    if (!expectedSecret) {
      return jsonResponse_({ ok: false, error: "WEBHOOK_SECRET is not configured." });
    }

    var rawBody = e && e.postData && e.postData.contents ? e.postData.contents : "{}";
    var data = JSON.parse(rawBody);
    var providedSecret = String(data.secret || "");

    if (!constantTimeEquals_(providedSecret, expectedSecret)) {
      return jsonResponse_({ ok: false, error: "Unauthorized webhook secret." });
    }

    var messages = Array.isArray(data.messages) ? data.messages : [];
    var sentCount = 0;
    var failed = [];

    for (var i = 0; i < messages.length; i++) {
      var msg = messages[i];
      if (!msg || !msg.to || !msg.subject) {
        failed.push(i);
        continue;
      }
      try {
        MailApp.sendEmail({
          to: String(msg.to),
          subject: String(msg.subject),
          body: String(msg.plain_body || ""),
          htmlBody: String(msg.html_body || "")
        });
        sentCount += 1;
      } catch (sendError) {
        failed.push(i);
      }
    }

    return jsonResponse_({ ok: true, sent_count: sentCount, failed_indexes: failed });
  } catch (err) {
    return jsonResponse_({ ok: false, error: "Unable to process email request." });
  }
}
