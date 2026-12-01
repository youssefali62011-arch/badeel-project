# Tamper-evident change log (hash chain)

Issue #26. Code: `badeel/services/auditchain.py`. Tests: `tests/test_audit_chain.py`.

## بالعربي: الفكرة في سطرين

جدول `audit_log` بيسجّل كل تغيير مهم: مين عمل إيه وإمتى. قبل كده، أي حد يوصل للداتابيز كان يقدر يعدّل سطر أو يمسحه ومحدش يعرف.
دلوقتي كل سطر معاه **بصمة** (`row_hash`) محسوبة من بياناته **ومن بصمة السطر اللي قبله**، فالسطور بقت **سلسلة**.
لو حد عدّل سطر أو مسحه أو بدّل مكانه، السلسلة بتتقطع عنده، والموقع بيقول رقم السطر.

| حصل إيه | بيتكشف إزاي | الرسالة |
|---|---|---|
| حد عدّل سطر (التفاصيل، أو مين عمله، أو الوقت) | بصمة السطر مش مطابقة لبياناته | `row N was changed` |
| حد مسح سطر من النص | السطر اللي بعده مش راكب على اللي قبله، وفيه رقم ناقص | `a row just before row N was deleted` |
| حد بدّل مكان سطرين | أول سطر فيهم بياناته مش مطابقة لبصمته | `row N was changed, or ... reordered` |
| حد ضاف سطر بـ SQL من برة الموقع | السطر مالوش بصمة | `row N was added without going through the application` |
| حد مسح **آخر** السطور | السلسلة لوحدها مش بتكشفها، فبتكشفها **البصمة اليومية** | `row N ... no longer exists` |
| حد كتب السجل كله من جديد وحسب كل البصمات | برضه البصمة اليومية | `does not match the daily anchor` |

**البصمة اليومية:** مرة في اليوم، آخر رقم سطر وبصمته بيتحفظوا في ملف **برة الداتابيز** (`instance/audit_anchors.jsonl`).
ده بيحصل لوحده لما الأدمن يفتح لوحة التحكم أو سجل التغييرات، أو لما حد يشغّل `verify-audit-log`، **وبس لو السجل سليم**.
وعلشان الحماية تبقى حقيقية، الملف ده لازم يتنسخ مكان تاني (إيميل، أو repo خاص)، لأن اللي متحكم في السيرفر متحكم في الملف كمان.

### إزاي تجربه

```bash
python manage.py verify-audit-log      # «السجل سليم» وكود خروج 0، أو رقم أول سطر فيه تلاعب وكود خروج 1
python manage.py anchor-audit-log      # يحفظ بصمة دلوقتي حالًا، من غير ما يستنى اليوم
```

وفي الموقع: **لوحة الأدمن** فيها مربع «سلامة سجل التغييرات». أخضر لو سليم، وأحمر برقم السطر لو فيه تلاعب.
و**سجل التغييرات** نفسه بيلوّن السطر اللي فيه المشكلة بالأحمر.

**جرّب التلاعب بنفسك** (على نسخة تجريبية مش على الموقع الحقيقي):
```bash
python -c "import sqlite3; c=sqlite3.connect('instance/badeel.db'); c.execute(\"UPDATE audit_log SET detail='hacked' WHERE id=2\"); c.commit()"
python manage.py verify-audit-log      # Tampering detected: row 2 was changed ...
```

---

## For the design chapter

**Tamper-evident change log.** Every change made by an administrator or a pharmacist is
recorded in `audit_log`. To make that record trustworthy even against someone with direct
access to the database file, each row stores `row_hash = SHA-256(h_prev ‖ id ‖ user_id ‖
action ‖ detail ‖ created_at)`, where `h_prev` is the hash of the previous row and the first
row uses a fixed genesis value (64 zeros). The fields are serialised as a JSON array, so no two
different rows can produce the same input. Verification walks the log in id order and
recomputes each hash from the *stored* previous hash. The first row whose hash does not match
is reported, which localises the change: an edited row fails at itself, a deleted row fails at
its successor (and leaves a gap in the ids, which `AUTOINCREMENT` never reuses), and two swapped
rows fail at the first of them. A row inserted with SQL instead of through the application has
no hash and is reported too.

A hash chain alone cannot detect *truncation* (deleting the newest rows) or a complete rewrite
in which every hash is recomputed. Following Crosby and Wallach [1], the system therefore
publishes a commitment outside the log: once a day, and only after a successful verification,
the id and hash of the last row are appended to `audit_anchors.jsonl`, a file outside the
database. Verification checks that every anchored row still exists with the same hash. The
guarantee is as strong as the place the anchors are kept: anchors on the same server protect
against someone who can change the database but not the file system; copying them off the
server (by e-mail or to a separate repository) protects against an administrator of the server
as well.

To avoid two concurrent requests linking to the same parent, a new row is inserted *first*,
which takes SQLite's single write lock; the previous hash is read and the new hash written
inside the same transaction. Logs written before this feature are chained once on start-up,
but only if no row has a hash yet, so a row slipped into an existing chain is never silently
accepted.

**Evaluation.** Sixteen automated tests (`tests/test_audit_chain.py`) edit, delete, swap and
insert rows, truncate the log and rewrite the whole chain, and check that each case is detected
at the right row, that an intact log passes, that the command exits with code 1, and that the
admin pages show the result. Verifying the chain is linear in the number of rows; it runs each
time the admin dashboard or the change log is opened.

**Limitations.** The chain proves that the log was not changed after the fact; it cannot prove
that the application recorded an event in the first place. A user's account must never be
deleted (accounts are disabled instead), because `ON DELETE SET NULL` on `audit_log.user_id`
would change old rows and be reported as tampering. Wiping the log on purpose
(`manage.py reset-demo`) also deletes the anchors.

[1] S. A. Crosby and D. S. Wallach, "Efficient Data Structures for Tamper-Evident Logging,"
in *Proc. 18th USENIX Security Symposium*, Montreal, Canada, 2009. https://www.usenix.org/conference/usenixsecurity09/technical-sessions/presentation/efficient-data-structures-tamper-evident
