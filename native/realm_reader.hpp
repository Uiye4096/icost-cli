// Native read-only Realm Core 13.22.0 query engine for icost-cli.
// Included inside the anonymous namespace of native/realm_writer.cpp.
// Implements the exact JSON stdin/stdout/stderr contract of src/realm-reader.cjs
// without Node.js startup overhead or Format 23->24 temporary copy upgrades.

#pragma once

namespace reader_impl {

struct QueryError : public std::exception {
    std::string code;
    std::string msg;
    QueryError(std::string c, std::string m) : code(std::move(c)), msg(std::move(m)) {}
    const char* what() const noexcept override { return msg.c_str(); }
};

[[noreturn]] inline void fail_query(const std::string& code, const std::string& msg)
{
    throw QueryError(code, msg);
}

// --------------------------------------------------------------------------- minimal JSON parser

struct JsonVal {
    enum Kind { NUL, BOOL, NUM, STR, ARR, OBJ } kind = NUL;
    bool b = false;
    double num = 0.0;
    bool is_int = false;
    int64_t inum = 0;
    std::string str;
    std::vector<JsonVal> arr;
    std::map<std::string, JsonVal> obj;

    bool has(const std::string& k) const { return kind == OBJ && obj.find(k) != obj.end(); }
    const JsonVal* get(const std::string& k) const
    {
        if (kind != OBJ) return nullptr;
        auto it = obj.find(k);
        return it == obj.end() ? nullptr : &it->second;
    }
};

struct JsonParser {
    const std::string& s;
    size_t i = 0;

    void ws()
    {
        while (i < s.size() && (s[i] == ' ' || s[i] == '\t' || s[i] == '\r' || s[i] == '\n')) ++i;
    }

    static void append_utf8(std::string& out, uint32_t cp)
    {
        if (cp <= 0x7F) {
            out.push_back(static_cast<char>(cp));
        }
        else if (cp <= 0x7FF) {
            out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
        else if (cp <= 0xFFFF) {
            out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
        else {
            out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
    }

    uint32_t parse_hex4()
    {
        if (i + 4 > s.size()) fail_query("READER_FAILED", "truncated \\u escape in JSON");
        uint32_t v = 0;
        for (int k = 0; k < 4; ++k) {
            char c = s[i++];
            v <<= 4;
            if (c >= '0' && c <= '9') v |= static_cast<uint32_t>(c - '0');
            else if (c >= 'a' && c <= 'f') v |= static_cast<uint32_t>(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') v |= static_cast<uint32_t>(c - 'A' + 10);
            else fail_query("READER_FAILED", "invalid hex in \\u escape");
        }
        return v;
    }

    std::string parse_str()
    {
        if (i >= s.size() || s[i] != '"') fail_query("READER_FAILED", "expected '\"'");
        ++i;
        std::string out;
        while (i < s.size()) {
            char c = s[i++];
            if (c == '"') return out;
            if (c == '\\') {
                if (i >= s.size()) fail_query("READER_FAILED", "truncated string escape");
                char e = s[i++];
                switch (e) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u': {
                        uint32_t cp = parse_hex4();
                        if (cp >= 0xD800 && cp <= 0xDBFF && i + 2 <= s.size() && s[i] == '\\' && s[i + 1] == 'u') {
                            i += 2;
                            uint32_t lo = parse_hex4();
                            if (lo >= 0xDC00 && lo <= 0xDFFF) {
                                cp = 0x10000 + (((cp - 0xD800) << 10) | (lo - 0xDC00));
                            }
                        }
                        append_utf8(out, cp);
                        break;
                    }
                    default: fail_query("READER_FAILED", "unknown JSON escape");
                }
            }
            else {
                out.push_back(c);
            }
        }
        fail_query("READER_FAILED", "unterminated JSON string");
    }

    JsonVal parse_val()
    {
        ws();
        if (i >= s.size()) fail_query("READER_FAILED", "unexpected end of JSON");
        char c = s[i];
        if (c == 'n') {
            if (s.compare(i, 4, "null") != 0) fail_query("READER_FAILED", "invalid token");
            i += 4;
            return JsonVal {};
        }
        if (c == 't') {
            if (s.compare(i, 4, "true") != 0) fail_query("READER_FAILED", "invalid token");
            i += 4;
            JsonVal v;
            v.kind = JsonVal::BOOL;
            v.b = true;
            return v;
        }
        if (c == 'f') {
            if (s.compare(i, 5, "false") != 0) fail_query("READER_FAILED", "invalid token");
            i += 5;
            JsonVal v;
            v.kind = JsonVal::BOOL;
            v.b = false;
            return v;
        }
        if (c == '"') {
            JsonVal v;
            v.kind = JsonVal::STR;
            v.str = parse_str();
            return v;
        }
        if (c == '[') {
            ++i;
            JsonVal v;
            v.kind = JsonVal::ARR;
            ws();
            if (i < s.size() && s[i] == ']') { ++i; return v; }
            while (true) {
                v.arr.push_back(parse_val());
                ws();
                if (i >= s.size()) fail_query("READER_FAILED", "unterminated array");
                if (s[i] == ']') { ++i; return v; }
                if (s[i] != ',') fail_query("READER_FAILED", "expected ',' or ']'");
                ++i;
            }
        }
        if (c == '{') {
            ++i;
            JsonVal v;
            v.kind = JsonVal::OBJ;
            ws();
            if (i < s.size() && s[i] == '}') { ++i; return v; }
            while (true) {
                ws();
                std::string k = parse_str();
                ws();
                if (i >= s.size() || s[i] != ':') fail_query("READER_FAILED", "expected ':'");
                ++i;
                v.obj[std::move(k)] = parse_val();
                ws();
                if (i >= s.size()) fail_query("READER_FAILED", "unterminated object");
                if (s[i] == '}') { ++i; return v; }
                if (s[i] != ',') fail_query("READER_FAILED", "expected ',' or '}'");
                ++i;
            }
        }
        if (c == '-' || (c >= '0' && c <= '9')) {
            size_t start = i;
            if (s[i] == '-') ++i;
            while (i < s.size() && s[i] >= '0' && s[i] <= '9') ++i;
            bool is_float = false;
            if (i < s.size() && s[i] == '.') {
                is_float = true;
                ++i;
                while (i < s.size() && s[i] >= '0' && s[i] <= '9') ++i;
            }
            if (i < s.size() && (s[i] == 'e' || s[i] == 'E')) {
                is_float = true;
                ++i;
                if (i < s.size() && (s[i] == '+' || s[i] == '-')) ++i;
                while (i < s.size() && s[i] >= '0' && s[i] <= '9') ++i;
            }
            std::string tok = s.substr(start, i - start);
            char* endp = nullptr;
            double d = std::strtod(tok.c_str(), &endp);
            if (!endp || *endp != '\0' || !std::isfinite(d)) fail_query("READER_FAILED", "invalid number");
            JsonVal v;
            v.kind = JsonVal::NUM;
            v.num = d;
            if (!is_float) {
                char* ie = nullptr;
                errno = 0;
                long long iv = std::strtoll(tok.c_str(), &ie, 10);
                if (errno == 0 && ie && *ie == '\0') {
                    v.is_int = true;
                    v.inum = static_cast<int64_t>(iv);
                }
            }
            return v;
        }
        fail_query("READER_FAILED", "unexpected character in JSON");
    }
};

inline JsonVal parse_json(const std::string& text)
{
    JsonParser p {text, 0};
    JsonVal v = p.parse_val();
    p.ws();
    if (p.i != text.size()) fail_query("READER_FAILED", "trailing data in JSON");
    return v;
}

// --------------------------------------------------------------------------- fast JSON writer

struct JsonWriter {
    std::string out;

    explicit JsonWriter(size_t reserve_bytes = 4096) { out.reserve(reserve_bytes); }

    void raw(const char* s) { out.append(s); }
    void raw(const std::string& s) { out.append(s); }
    void ch(char c) { out.push_back(c); }

    void str(const std::string& s) { str_view(s.data(), s.size()); }

    void str_view(const char* data, size_t len)
    {
        out.push_back('"');
        for (size_t i = 0; i < len; ++i) {
            unsigned char c = static_cast<unsigned char>(data[i]);
            switch (c) {
                case '"': out.append("\\\""); break;
                case '\\': out.append("\\\\"); break;
                case '\b': out.append("\\b"); break;
                case '\f': out.append("\\f"); break;
                case '\n': out.append("\\n"); break;
                case '\r': out.append("\\r"); break;
                case '\t': out.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        char buf[8];
                        std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                        out.append(buf);
                    }
                    else {
                        out.push_back(static_cast<char>(c));
                    }
            }
        }
        out.push_back('"');
    }

    void key(const char* k, bool comma = false)
    {
        if (comma) out.push_back(',');
        str_view(k, std::strlen(k));
        out.push_back(':');
    }

    void key_str(const std::string& k, bool comma = false)
    {
        if (comma) out.push_back(',');
        str(k);
        out.push_back(':');
    }

    void null_val() { out.append("null"); }
    void bool_val(bool b) { out.append(b ? "true" : "false"); }

    void int_val(int64_t v)
    {
        char buf[32];
        auto res = std::to_chars(buf, buf + sizeof(buf), v);
        out.append(buf, res.ptr);
    }

    void uint_val(uint64_t v)
    {
        char buf[32];
        auto res = std::to_chars(buf, buf + sizeof(buf), v);
        out.append(buf, res.ptr);
    }

    void double_val(double d)
    {
        if (!std::isfinite(d)) {
            out.append("null");
            return;
        }
        if (d == 0.0) {
            out.push_back('0');
            return;
        }
        if (std::floor(d) == d && std::fabs(d) <= 9007199254740991.0) {
            int_val(static_cast<int64_t>(d));
            return;
        }
        char buf[64];
        auto res = std::to_chars(buf, buf + sizeof(buf), d);
        if (res.ec == std::errc()) {
            out.append(buf, res.ptr);
            return;
        }
        int n = std::snprintf(buf, sizeof(buf), "%.17g", d);
        out.append(buf, n > 0 ? static_cast<size_t>(n) : 0);
    }

    void opt_str(const std::optional<std::string>& s)
    {
        if (!s.has_value()) null_val();
        else str(*s);
    }

    void json_val(const JsonVal& v)
    {
        switch (v.kind) {
            case JsonVal::NUL: null_val(); break;
            case JsonVal::BOOL: bool_val(v.b); break;
            case JsonVal::NUM:
                if (v.is_int) int_val(v.inum);
                else double_val(v.num);
                break;
            case JsonVal::STR: str(v.str); break;
            case JsonVal::ARR:
                ch('[');
                for (size_t i = 0; i < v.arr.size(); ++i) {
                    if (i) ch(',');
                    json_val(v.arr[i]);
                }
                ch(']');
                break;
            case JsonVal::OBJ: {
                ch('{');
                bool first = true;
                for (const auto& [k, val] : v.obj) {
                    key_str(k, !first);
                    first = false;
                    json_val(val);
                }
                ch('}');
                break;
            }
        }
    }
};

// --------------------------------------------------------------------------- path & schema validation

inline std::string validate_snapshot_path(const std::string& file)
{
    if (file.empty()) fail_query("UNSAFE_SNAPSHOT", "Snapshot must be a regular file");
    struct stat lst {};
    if (::lstat(file.c_str(), &lst) != 0 || S_ISLNK(lst.st_mode)) {
        fail_query("UNSAFE_SNAPSHOT", "Snapshot must be a regular file");
    }
    auto slash = file.find_last_of('/');
    std::string parent = (slash == std::string::npos) ? "." : (slash == 0 ? "/" : file.substr(0, slash));
    std::string base = (slash == std::string::npos) ? file : file.substr(slash + 1);
    struct stat plst {};
    if (::lstat(parent.c_str(), &plst) != 0 || S_ISLNK(plst.st_mode)) {
        fail_query("UNSAFE_SNAPSHOT", "Snapshot parent cannot be a link");
    }
    char real_parent_buf[PATH_MAX];
    if (!::realpath(parent.c_str(), real_parent_buf)) {
        fail_query("UNSAFE_SNAPSHOT", "Only a private, immediate temporary snapshot is allowed");
    }
    std::string real_parent(real_parent_buf);
    struct stat pstat {};
    struct stat fstat_s {};
    if (::stat(real_parent.c_str(), &pstat) != 0 || ::stat(file.c_str(), &fstat_s) != 0) {
        fail_query("UNSAFE_SNAPSHOT", "Only a private, immediate temporary snapshot is allowed");
    }
    const char* tmp_env = std::getenv("TMPDIR");
    std::string tmp_str = (tmp_env && *tmp_env) ? std::string(tmp_env) : std::string("/tmp");
    while (tmp_str.size() > 1 && tmp_str.back() == '/') tmp_str.pop_back();
    char real_tmp_buf[PATH_MAX];
    if (!::realpath(tmp_str.c_str(), real_tmp_buf)) {
        fail_query("UNSAFE_SNAPSHOT", "Only a private, immediate temporary snapshot is allowed");
    }
    std::string real_tmp(real_tmp_buf);
    auto pslash = real_parent.find_last_of('/');
    std::string grand_parent = (pslash == std::string::npos) ? "" : (pslash == 0 ? "/" : real_parent.substr(0, pslash));
    std::string parent_base = (pslash == std::string::npos) ? real_parent : real_parent.substr(pslash + 1);

    uid_t me = ::getuid();
    if (fstat_s.st_nlink != 1 || fstat_s.st_uid != me || (fstat_s.st_mode & 0077) != 0 ||
        grand_parent != real_tmp || parent_base.rfind("icost-cli-", 0) != 0 ||
        base != "snapshot.realm" || !S_ISREG(fstat_s.st_mode) ||
        (pstat.st_mode & 0777) != 0700 || pstat.st_uid != me) {
        fail_query("UNSAFE_SNAPSHOT", "Only a private, immediate temporary snapshot is allowed");
    }
    char real_file_buf[PATH_MAX];
    if (!::realpath(file.c_str(), real_file_buf)) {
        fail_query("UNSAFE_SNAPSHOT", "Only a private, immediate temporary snapshot is allowed");
    }
    return std::string(real_file_buf);
}

inline std::string prop_type_name(realm::PropertyType pt)
{
    auto base = pt & ~realm::PropertyType::Flags;
    switch (base) {
        case realm::PropertyType::Int: return "int";
        case realm::PropertyType::Bool: return "bool";
        case realm::PropertyType::Float: return "float";
        case realm::PropertyType::Double: return "double";
        case realm::PropertyType::String: return "string";
        case realm::PropertyType::Data: return "data";
        case realm::PropertyType::Date: return "date";
        case realm::PropertyType::Object: return "object";
        default: return "other";
    }
}

inline void validate_schema_group(uint64_t schema_ver, const realm::Schema& schema)
{
    static const char* kIssueFeedback =
        "Try `icost update` (or `brew upgrade Uiye4096/tap/icost-cli`) first to upgrade to the latest version. "
        "If you are already on the latest version, please report your iCost version and the output of "
        "`icost doctor --json` at https://github.com/Uiye4096/icost-cli/issues.";
    if (!is_supported_schema(schema_ver)) {
        fail_query("SCHEMA_UNSUPPORTED",
                   "Validated schemas are 25101000101, 26081900101; found " + std::to_string(schema_ver) + ". " + kIssueFeedback);
    }
    auto find_model = [&](const char* name) -> const realm::ObjectSchema* {
        auto it = schema.find(name);
        return it == schema.end() ? nullptr : &(*it);
    };
    auto req = [&](const char* cls, std::initializer_list<std::pair<const char*, const char*>> props) {
        const auto* m = find_model(cls);
        for (auto [field, expected] : props) {
            const realm::Property* p = m ? m->property_for_name(field) : nullptr;
            if (!p || prop_type_name(p->type) != expected) {
                fail_query("SCHEMA_UNSUPPORTED",
                           std::string("Expected ") + cls + "." + field + " to have type " + expected);
            }
        }
    };
    req("ICAssetModel", {
        {"pKey", "string"}, {"accountName", "string"}, {"currency", "string"}, {"status", "int"},
        {"isArchieve", "bool"}, {"isHidden", "bool"}, {"noUsedToRecord", "bool"},
        {"accountType", "int"}, {"depositType", "int"}, {"price", "string"}, {"preferBookKey", "string"},
        {"classifyName", "string"}, {"iconColorHex", "string"}, {"groupId", "string"},
        {"isNoCount", "bool"}, {"isHiddenCount", "bool"}, {"borrowStartTp", "double"},
        {"borrowEndTp", "double"}, {"remark", "string"}, {"modifyTp", "double"},
        {"syncStatus", "int"}, {"timestamp", "double"},
    });
    req("ICMutipleBookModel", {
        {"pKey", "string"}, {"title", "string"}, {"status", "int"}, {"isArchived", "bool"}, {"currency", "string"},
    });
    req("ICRecordTypeModelV2", {
        {"pKey", "string"}, {"title", "string"}, {"bookId", "string"}, {"type", "int"}, {"level", "int"},
        {"status", "int"}, {"isDeleted", "bool"}, {"isArchived", "bool"}, {"releatedTypePkey", "string"},
        {"imageName", "string"}, {"index", "int"}, {"iconColorHex", "string"}, {"iconStyle", "int"},
        {"isDefault", "int"}, {"customIconUrl", "string"}, {"timestamp", "double"},
        {"modifyTp", "double"}, {"syncStatus", "int"},
    });
    req("ICRecordModel", {
        {"pKey", "string"}, {"mutipleBookPkey", "string"}, {"typePkey", "string"}, {"price", "string"},
        {"currency", "string"}, {"type", "int"}, {"status", "int"}, {"remark", "string"},
        {"accountID", "string"}, {"fromAccountID", "string"}, {"toAccountID", "string"},
        {"isNotCountOutcome", "bool"}, {"isNoCountBudget", "bool"}, {"tagKeys", "string"},
        {"locationName", "string"}, {"locationShortName", "string"}, {"locationInfo", "string"},
        {"timestamp", "double"}, {"modifyTp", "double"},
        {"claimStatusType", "int"}, {"claimId", "string"}, {"isCustomClaim", "bool"}, {"realClaimPrice", "string"},
        {"refundPrice", "string"}, {"refundRelatedPkey", "string"}, {"refundStatusType", "int"},
        {"transferType", "int"}, {"feePrice", "string"}, {"feeRelatedPkey", "string"},
        {"discountPrice", "string"}, {"discountRelatedPkey", "string"}, {"rates", "string"},
        {"totalInstallmentCount", "int"}, {"currentInstallmentIndex", "int"}, {"installmentPKey", "string"},
        {"originalInstallmentPKey", "string"}, {"isOriginInstallment", "bool"}, {"isNotCountAsset", "bool"},
        {"assetUpdateType", "int"}, {"combinationFlag", "int"}, {"combinationRelatedPkey", "string"},
        {"extraPrice", "string"}, {"autoAccountKey", "string"}, {"isAutoRecord", "bool"},
        {"feeInAssetPkey", "string"}, {"discountInAssetPkey", "string"},
    });
    req("ICRecordTagModel", {
        {"pKey", "string"}, {"modifyTp", "double"}, {"syncStatus", "int"}, {"status", "int"},
        {"timestamp", "double"}, {"title", "string"}, {"index", "int"}, {"groupId", "string"},
        {"colorhex", "string"}, {"isArchived", "bool"},
    });
    req("ICRecordTagGroupModel", {
        {"pKey", "string"}, {"modifyTp", "double"}, {"syncStatus", "int"}, {"status", "int"},
        {"timestamp", "double"}, {"title", "string"}, {"index", "int"}, {"isArchived", "bool"},
    });
    req("ICAssetSortModel", {
        {"pKey", "string"}, {"modifyTp", "double"}, {"syncStatus", "int"}, {"status", "int"},
        {"timestamp", "double"}, {"accountIDs", "data"}, {"bookAccountIDsJson", "string"}, {"modelType", "int"},
    });
    req("ICAssetGroupModel", {
        {"pKey", "string"}, {"modifyTp", "double"}, {"syncStatus", "int"}, {"status", "int"},
        {"timestamp", "double"}, {"title", "string"}, {"bookId", "string"}, {"isCommon", "bool"},
    });
    req("ICSavingRecordModel", {
        {"pKey", "string"}, {"modifyTp", "double"}, {"syncStatus", "int"}, {"status", "int"},
        {"timestamp", "double"}, {"planName", "string"}, {"iconName", "string"}, {"iconColorHex", "string"},
        {"iconStyle", "int"}, {"planType", "int"}, {"startTp", "double"}, {"endTp", "double"},
        {"cycleType", "int"}, {"depositPrice", "string"}, {"currency", "string"}, {"continuousTime", "string"},
        {"targetPrice", "string"}, {"savedPrice", "string"}, {"enableTransfer", "bool"},
        {"startPrice", "string"}, {"deltaPrice", "string"}, {"relatedJson", "string"},
        {"clickjs", "string"}, {"isArchived", "bool"},
    });
    // Optional 4.8 field
    if (const auto* m = find_model("ICAssetSortModel")) {
        if (const auto* p = m->property_for_name("regularAccountingIDs")) {
            if (prop_type_name(p->type) != "data") {
                fail_query("SCHEMA_UNSUPPORTED",
                           "Expected optional ICAssetSortModel.regularAccountingIDs to have type data when present");
            }
        }
    }
}

// --------------------------------------------------------------------------- request validation

inline bool is_upper_currency(const std::string& s)
{
    return s.size() == 3 && s[0] >= 'A' && s[0] <= 'Z' && s[1] >= 'A' && s[1] <= 'Z' && s[2] >= 'A' && s[2] <= 'Z';
}

inline bool is_valid_marker(const std::string& s)
{
    if (s.rfind("icost-cli:", 0) != 0) return false;
    size_t len = s.size() - 10;
    if (len < 1 || len > 64) return false;
    for (size_t i = 10; i < s.size(); ++i) {
        unsigned char c = static_cast<unsigned char>(s[i]);
        bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-';
        if (!ok) return false;
    }
    return true;
}

inline bool is_uuid_upper(const std::string& s)
{
    if (s.size() != 36) return false;
    for (size_t i = 0; i < 36; ++i) {
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (s[i] != '-') return false;
        }
        else {
            char c = s[i];
            if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'F'))) return false;
        }
    }
    return true;
}

inline void validate_request(const JsonVal& req)
{
    static const std::unordered_set<std::string> kActions = {
        "doctor", "books", "budgets", "accounts", "assetGroups", "categories", "records", "tags", "context",
        "catalog", "finance", "fullAudit", "recordLookup", "accountLookup", "accountAnchors", "currencyRates",
        "writeContext", "savings", "debts", "regularPlans", "templates", "images", "systemTables"
    };
    const JsonVal* act_v = req.get("action");
    if (!act_v || act_v->kind != JsonVal::STR || !kActions.count(act_v->str)) {
        fail_query("INVALID_QUERY", "Unsupported reader action");
    }
    const std::string& action = act_v->str;

    auto check_bool = [&](const char* k) {
        if (const JsonVal* v = req.get(k)) {
            if (v->kind != JsonVal::BOOL) fail_query("INVALID_QUERY", std::string(k) + " must be boolean");
        }
    };
    for (const char* k : {"allBooks", "includeInactive", "includeArchived", "includeBudgets",
                          "includeRecordPkeys", "includeRegularPlans", "includeInstallmentRecords", "includeTemplates"}) {
        check_bool(k);
    }
    if (const JsonVal* cv = req.get("currency")) {
        if (cv->kind != JsonVal::STR || !is_upper_currency(cv->str)) {
            fail_query("INVALID_QUERY", "currency must be an uppercase three-letter code");
        }
    }
    if (action == "finance") {
        const JsonVal* fv = req.get("fromEpochMs");
        const JsonVal* tv = req.get("toEpochMs");
        if (!fv || fv->kind != JsonVal::NUM || !tv || tv->kind != JsonVal::NUM ||
            tv->num <= fv->num || (tv->num - fv->num) > 367.0 * 86400000.0) {
            fail_query("INVALID_QUERY", "Finance export requires a bounded date range of at most 367 days");
        }
    }
    if (action == "categories") {
        const JsonVal* bid = req.get("bookId");
        const JsonVal* bk = req.get("book");
        if (bid && bk) fail_query("INVALID_QUERY", "Use either bookId or book, not both");
        const JsonVal* sel = bk ? bk : bid;
        if (!sel || sel->kind != JsonVal::STR || sel->str.empty() || sel->str.size() > 512) {
            fail_query("INVALID_QUERY", "A stable book ID is required");
        }
    }
    if (action == "records") {
        const JsonVal* ab = req.get("allBooks");
        if (ab && ab->b) {
            if (req.has("bookId") || req.has("book")) {
                fail_query("INVALID_QUERY", "Use either bookId or allBooks, not both");
            }
        }
        else {
            const JsonVal* bid = req.get("bookId");
            const JsonVal* bk = req.get("book");
            if (bid && bk) fail_query("INVALID_QUERY", "Use either bookId or book, not both");
            const JsonVal* sel = bk ? bk : bid;
            if (!sel || sel->kind != JsonVal::STR || sel->str.empty() || sel->str.size() > 512) {
                fail_query("INVALID_QUERY", "A stable book ID is required");
            }
        }
        const JsonVal* lim = req.get("limit");
        const JsonVal* off = req.get("offset");
        if (!lim || lim->kind != JsonVal::NUM || !lim->is_int || lim->inum < 1 || lim->inum > 500 ||
            !off || off->kind != JsonVal::NUM || !off->is_int || off->inum < 0 || off->inum > 1000000) {
            fail_query("INVALID_QUERY", "Invalid page bounds");
        }
        const JsonVal* fv = req.get("fromEpochMs");
        const JsonVal* tv = req.get("toEpochMs");
        if (fv && fv->kind != JsonVal::NUL && fv->kind != JsonVal::NUM) fail_query("INVALID_QUERY", "Invalid date boundary");
        if (tv && tv->kind != JsonVal::NUL && tv->kind != JsonVal::NUM) fail_query("INVALID_QUERY", "Invalid date boundary");
        if (fv && fv->kind == JsonVal::NUM && tv && tv->kind == JsonVal::NUM && fv->num >= tv->num) {
            fail_query("INVALID_QUERY", "Expected a half-open increasing date range");
        }
    }
    if (action == "context") {
        const JsonVal* sel = req.get("book");
        if (!sel || (sel->kind == JsonVal::STR && sel->str.empty())) sel = req.get("bookId");
        if (!sel || sel->kind != JsonVal::STR || sel->str.empty() || sel->str.size() > 512) {
            fail_query("INVALID_QUERY", "A book name or ID is required");
        }
        const JsonVal* mv = req.get("marker");
        if (!mv || mv->kind != JsonVal::STR || !is_valid_marker(mv->str)) {
            fail_query("INVALID_QUERY", "A bounded CLI marker is required");
        }
    }
    if (action == "recordLookup") {
        const JsonVal* v = req.get("recordId");
        if (!v || v->kind != JsonVal::STR || v->str.empty() || v->str.size() > 512) {
            fail_query("INVALID_QUERY", "recordId must be a non-empty string up to 512 characters");
        }
    }
    if (action == "accountLookup" || action == "accountAnchors") {
        const JsonVal* v = req.get("accountId");
        if (!v || v->kind != JsonVal::STR || v->str.empty() || v->str.size() > 512) {
            fail_query("INVALID_QUERY", "accountId must be a non-empty string up to 512 characters");
        }
    }
    if (action == "accountAnchors") {
        if (const JsonVal* lv = req.get("limit")) {
            if (lv->kind != JsonVal::NUM || !lv->is_int || lv->inum < 1 || lv->inum > 20) {
                fail_query("INVALID_QUERY", "accountAnchors limit must be an integer 1..20");
            }
        }
    }
    if (action == "writeContext") {
        for (const char* k : {"recordId", "accountId", "tagId", "tagGroupId", "categoryId", "savingId", "claimId",
                              "budgetId", "bookId", "refundKey", "refundFallbackKey", "feeKey", "batchId",
                              "combinationId", "regularId", "installmentId", "templateId",
                              "accountSelector", "tagSelector", "savingSelector"}) {
            if (const JsonVal* v = req.get(k)) {
                if (v->kind != JsonVal::STR || v->str.empty() || v->str.size() > 512) {
                    fail_query("INVALID_QUERY", std::string(k) + " must be a non-empty string up to 512 characters");
                }
            }
        }
        if (const JsonVal* ak = req.get("accountKind")) {
            if (ak->kind != JsonVal::STR || (ak->str != "borrow" && ak->str != "lend")) {
                fail_query("INVALID_QUERY", "accountKind must be borrow or lend");
            }
        }
        if (const JsonVal* br = req.get("batchRequestIds")) {
            if (br->kind != JsonVal::ARR || br->arr.size() > 500) {
                fail_query("INVALID_QUERY", "batchRequestIds must be an array of up to 500 non-empty request IDs");
            }
            for (const auto& el : br->arr) {
                if (el.kind != JsonVal::STR || el.str.empty() || el.str.size() > 128) {
                    fail_query("INVALID_QUERY", "batchRequestIds must be an array of up to 500 non-empty request IDs");
                }
            }
        }
        if (const JsonVal* rids = req.get("recordIds")) {
            if (rids->kind != JsonVal::ARR || rids->arr.size() > 5000) {
                fail_query("INVALID_QUERY", "recordIds must be an array of up to 5000 non-empty record IDs");
            }
            for (const auto& el : rids->arr) {
                if (el.kind != JsonVal::STR || el.str.empty() || el.str.size() > 512) {
                    fail_query("INVALID_QUERY", "recordIds must be an array of up to 5000 non-empty record IDs");
                }
            }
        }
        if (const JsonVal* nw = req.get("nowEpochMs")) {
            if (nw->kind != JsonVal::NUM) fail_query("INVALID_QUERY", "nowEpochMs must be a finite number");
        }
    }
}

// --------------------------------------------------------------------------- Realm column helpers

inline std::optional<std::string> col_str(const realm::Obj& obj, realm::ColKey col)
{
    if (!col) return std::nullopt;
    realm::Mixed m = obj.get_any(col);
    if (m.is_null() || !m.is_type(realm::type_String)) return std::nullopt;
    auto sd = m.get_string();
    return std::string(sd.data(), sd.size());
}

inline int64_t col_int(const realm::Obj& obj, realm::ColKey col, int64_t def = 0)
{
    if (!col) return def;
    realm::Mixed m = obj.get_any(col);
    if (m.is_null() || !m.is_type(realm::type_Int)) return def;
    return m.get_int();
}

inline double col_dbl(const realm::Obj& obj, realm::ColKey col, double def = 0.0)
{
    if (!col) return def;
    realm::Mixed m = obj.get_any(col);
    if (m.is_null()) return def;
    if (m.is_type(realm::type_Double)) return m.get_double();
    if (m.is_type(realm::type_Float)) return static_cast<double>(m.get_float());
    if (m.is_type(realm::type_Int)) return static_cast<double>(m.get_int());
    return def;
}

inline bool col_bool(const realm::Obj& obj, realm::ColKey col, bool def = false)
{
    if (!col) return def;
    realm::Mixed m = obj.get_any(col);
    if (m.is_null() || !m.is_type(realm::type_Bool)) return def;
    return m.get_bool();
}

inline std::optional<std::string> col_bin_b64(const realm::Obj& obj, realm::ColKey col)
{
    if (!col) return std::nullopt;
    realm::Mixed m = obj.get_any(col);
    if (m.is_null()) return std::nullopt;
    if (m.is_type(realm::type_String)) {
        auto sd = m.get_string();
        return std::string(sd.data(), sd.size());
    }
    if (m.is_type(realm::type_Binary)) {
        auto bd = m.get_binary();
        return base64_encode(std::string(bd.data(), bd.size()));
    }
    return std::nullopt;
}

inline size_t col_bin_len(const realm::Obj& obj, realm::ColKey col)
{
    if (!col) return 0;
    realm::Mixed m = obj.get_any(col);
    if (m.is_null() || !m.is_type(realm::type_Binary)) return 0;
    return m.get_binary().size();
}

inline std::vector<std::string> split_char(const std::string& s, char sep, bool skip_empty = true)
{
    std::vector<std::string> out;
    size_t start = 0;
    while (start <= s.size()) {
        size_t pos = s.find(sep, start);
        if (pos == std::string::npos) pos = s.size();
        if (!skip_empty || pos > start) out.emplace_back(s.data() + start, pos - start);
        if (pos == s.size()) break;
        start = pos + 1;
    }
    return out;
}

inline std::string trim_ascii(const std::string& s)
{
    size_t a = 0, b = s.size();
    while (a < b && (s[a] == ' ' || s[a] == '\t' || s[a] == '\r' || s[a] == '\n')) ++a;
    while (b > a && (s[b - 1] == ' ' || s[b - 1] == '\t' || s[b - 1] == '\r' || s[b - 1] == '\n')) --b;
    return s.substr(a, b - a);
}

inline std::string ascii_lower(const std::string& s)
{
    std::string out = s;
    for (char& c : out) {
        if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
    }
    return out;
}

// --------------------------------------------------------------------------- table column caches & serializers

struct RecordCols {
    realm::ColKey pKey, mutipleBookPkey, typePkey, price, currency, type, status, remark;
    realm::ColKey accountID, fromAccountID, toAccountID, isNotCountOutcome, isNoCountBudget;
    realm::ColKey tagKeys, timestamp, modifyTp, typeIconTitle, typeIconName, syncStatus, rates;
    realm::ColKey imageKeys, images, claimRemark, locationName, locationShortName, locationInfo;
    // 27 financialContext columns
    realm::ColKey claimStatusType, claimId, isCustomClaim, realClaimPrice;
    realm::ColKey refundPrice, refundRelatedPkey, refundStatusType;
    realm::ColKey transferType, feePrice, feeRelatedPkey;
    realm::ColKey discountPrice, discountRelatedPkey;
    realm::ColKey totalInstallmentCount, currentInstallmentIndex, installmentPKey, originalInstallmentPKey;
    realm::ColKey isOriginInstallment, isNotCountAsset, assetUpdateType;
    realm::ColKey combinationFlag, combinationRelatedPkey, extraPrice;
    realm::ColKey autoAccountKey, isAutoRecord, feeInAssetPkey, discountInAssetPkey;

    explicit RecordCols(realm::ConstTableRef t)
    {
        if (!t) return;
        auto c = [&](const char* n) { return t->get_column_key(n); };
        pKey = c("pKey"); mutipleBookPkey = c("mutipleBookPkey"); typePkey = c("typePkey");
        price = c("price"); currency = c("currency"); type = c("type"); status = c("status");
        remark = c("remark"); accountID = c("accountID"); fromAccountID = c("fromAccountID");
        toAccountID = c("toAccountID"); isNotCountOutcome = c("isNotCountOutcome");
        isNoCountBudget = c("isNoCountBudget"); tagKeys = c("tagKeys");
        timestamp = c("timestamp"); modifyTp = c("modifyTp");
        typeIconTitle = c("typeIconTitle"); typeIconName = c("typeIconName");
        syncStatus = c("syncStatus"); rates = c("rates");
        imageKeys = c("imageKeys"); images = c("images"); claimRemark = c("claimRemark");
        locationName = c("locationName"); locationShortName = c("locationShortName");
        locationInfo = c("locationInfo");
        claimStatusType = c("claimStatusType"); claimId = c("claimId");
        isCustomClaim = c("isCustomClaim"); realClaimPrice = c("realClaimPrice");
        refundPrice = c("refundPrice"); refundRelatedPkey = c("refundRelatedPkey");
        refundStatusType = c("refundStatusType"); transferType = c("transferType");
        feePrice = c("feePrice"); feeRelatedPkey = c("feeRelatedPkey");
        discountPrice = c("discountPrice"); discountRelatedPkey = c("discountRelatedPkey");
        totalInstallmentCount = c("totalInstallmentCount");
        currentInstallmentIndex = c("currentInstallmentIndex");
        installmentPKey = c("installmentPKey");
        originalInstallmentPKey = c("originalInstallmentPKey");
        isOriginInstallment = c("isOriginInstallment");
        isNotCountAsset = c("isNotCountAsset");
        assetUpdateType = c("assetUpdateType");
        combinationFlag = c("combinationFlag");
        combinationRelatedPkey = c("combinationRelatedPkey");
        extraPrice = c("extraPrice");
        autoAccountKey = c("autoAccountKey"); isAutoRecord = c("isAutoRecord");
        feeInAssetPkey = c("feeInAssetPkey"); discountInAssetPkey = c("discountInAssetPkey");
    }

    void write_record(JsonWriter& w, const realm::Obj& r, bool detail) const
    {
        w.ch('{');
        w.key("id"); w.opt_str(col_str(r, pKey));
        w.key("bookId", true); w.opt_str(col_str(r, mutipleBookPkey));
        w.key("categoryId", true); w.opt_str(col_str(r, typePkey));
        w.key("amount", true); w.opt_str(col_str(r, price));
        w.key("currency", true); w.opt_str(col_str(r, currency));
        w.key("type", true); w.int_val(col_int(r, type));
        w.key("status", true); w.int_val(col_int(r, status));
        w.key("remark", true); w.opt_str(col_str(r, remark));
        w.key("accountId", true); w.opt_str(col_str(r, accountID));
        w.key("fromAccountId", true); w.opt_str(col_str(r, fromAccountID));
        w.key("toAccountId", true); w.opt_str(col_str(r, toAccountID));
        w.key("noCount", true); w.bool_val(col_bool(r, isNotCountOutcome));
        w.key("noBudget", true); w.bool_val(col_bool(r, isNoCountBudget));
        auto tk = col_str(r, tagKeys);
        w.key("tagKeys", true); w.opt_str(tk);
        w.key("timestamp", true); w.double_val(col_dbl(r, timestamp));
        w.key("modifyTp", true); w.double_val(col_dbl(r, modifyTp));
        w.key("financialContext", true);
        w.ch('{');
        w.key("claimStatusType"); w.int_val(col_int(r, claimStatusType));
        w.key("claimId", true); w.opt_str(col_str(r, claimId));
        w.key("isCustomClaim", true); w.bool_val(col_bool(r, isCustomClaim));
        w.key("realClaimPrice", true); w.opt_str(col_str(r, realClaimPrice));
        w.key("refundPrice", true); w.opt_str(col_str(r, refundPrice));
        w.key("refundRelatedPkey", true); w.opt_str(col_str(r, refundRelatedPkey));
        w.key("refundStatusType", true); w.int_val(col_int(r, refundStatusType));
        w.key("transferType", true); w.int_val(col_int(r, transferType));
        w.key("feePrice", true); w.opt_str(col_str(r, feePrice));
        w.key("feeRelatedPkey", true); w.opt_str(col_str(r, feeRelatedPkey));
        w.key("discountPrice", true); w.opt_str(col_str(r, discountPrice));
        w.key("discountRelatedPkey", true); w.opt_str(col_str(r, discountRelatedPkey));
        w.key("rates", true); w.opt_str(col_str(r, rates));
        w.key("totalInstallmentCount", true); w.int_val(col_int(r, totalInstallmentCount));
        w.key("currentInstallmentIndex", true); w.int_val(col_int(r, currentInstallmentIndex));
        w.key("installmentPKey", true); w.opt_str(col_str(r, installmentPKey));
        w.key("originalInstallmentPKey", true); w.opt_str(col_str(r, originalInstallmentPKey));
        w.key("isOriginInstallment", true); w.bool_val(col_bool(r, isOriginInstallment));
        w.key("isNotCountAsset", true); w.bool_val(col_bool(r, isNotCountAsset));
        w.key("assetUpdateType", true); w.int_val(col_int(r, assetUpdateType));
        w.key("combinationFlag", true); w.int_val(col_int(r, combinationFlag));
        w.key("combinationRelatedPkey", true); w.opt_str(col_str(r, combinationRelatedPkey));
        w.key("extraPrice", true); w.opt_str(col_str(r, extraPrice));
        w.key("autoAccountKey", true); w.opt_str(col_str(r, autoAccountKey));
        w.key("isAutoRecord", true); w.bool_val(col_bool(r, isAutoRecord));
        w.key("feeInAssetPkey", true); w.opt_str(col_str(r, feeInAssetPkey));
        w.key("discountInAssetPkey", true); w.opt_str(col_str(r, discountInAssetPkey));
        w.ch('}');
        if (detail) {
            w.key("categoryIconTitle", true); w.opt_str(col_str(r, typeIconTitle));
            w.key("categoryIconName", true); w.opt_str(col_str(r, typeIconName));
            w.key("syncStatus", true); w.int_val(col_int(r, syncStatus));
            w.key("rates", true); w.opt_str(col_str(r, rates));
            w.key("imageKeys", true); w.opt_str(col_str(r, imageKeys));
            w.key("hasImagesData", true); w.bool_val(col_bin_len(r, images) > 0);
            w.key("claimRemark", true); w.opt_str(col_str(r, claimRemark));
            w.key("locationName", true); w.opt_str(col_str(r, locationName));
            w.key("locationShortName", true); w.opt_str(col_str(r, locationShortName));
            w.key("locationInfo", true); w.opt_str(col_str(r, locationInfo));
            w.key("tagIds", true);
            w.ch('[');
            if (tk.has_value() && !tk->empty()) {
                auto parts = split_char(*tk, '#', true);
                for (size_t i = 0; i < parts.size(); ++i) {
                    if (i) w.ch(',');
                    w.str(parts[i]);
                }
            }
            w.ch(']');
        }
        w.ch('}');
    }
};

struct BookItem {
    std::string id;
    bool has_name = false;
    std::string name;
    std::optional<std::string> title;
    int64_t status = 0;
    bool archived = false;
    std::optional<std::string> currency;
    int64_t type = 0;
    std::optional<std::string> iconName;
    std::optional<std::string> iconColorHex;
    std::optional<std::string> customIconUrl;
    int64_t iconStyle = 0;
    bool isDefault = false;
    bool isBuiltinDefault = false;
    bool has_styleId = false;
    std::optional<std::string> styleId;
    double modifyTp = 0;
    int64_t syncStatus = 1;
    double timestamp = 0;

    bool active_status() const { return status == 0 || status == 1; }
    bool active() const { return active_status() && !archived; }

    void write(JsonWriter& w) const
    {
        w.ch('{');
        w.key("id"); w.str(id);
        if (has_name) { w.key("name", true); w.str(name); }
        w.key("title", true); w.opt_str(title);
        w.key("status", true); w.int_val(status);
        w.key("archived", true); w.bool_val(archived);
        w.key("currency", true); w.opt_str(currency);
        w.key("type", true); w.int_val(type);
        w.key("iconName", true); w.opt_str(iconName);
        w.key("iconColorHex", true); w.opt_str(iconColorHex);
        w.key("customIconUrl", true); w.opt_str(customIconUrl);
        w.key("iconStyle", true); w.int_val(iconStyle);
        w.key("isDefault", true); w.bool_val(isDefault);
        w.key("isBuiltinDefault", true); w.bool_val(isBuiltinDefault);
        if (has_styleId) { w.key("styleId", true); w.opt_str(styleId); }
        w.key("modifyTp", true); w.double_val(modifyTp);
        w.key("syncStatus", true); w.int_val(syncStatus);
        w.key("timestamp", true); w.double_val(timestamp);
        w.ch('}');
    }
};

struct AccountItem {
    std::string id;
    std::optional<std::string> title;
    std::optional<std::string> currency;
    int64_t status = 0;
    bool archived = false;
    bool hidden = false;
    bool noUsedToRecord = false;
    bool isNoCount = false;
    bool isHiddenCount = false;
    int64_t accountType = 0;
    int64_t depositType = 0;
    std::optional<std::string> rawPrice;
    std::optional<std::string> preferBookKey;
    std::optional<std::string> classifyName;
    std::optional<std::string> iconColorHex;
    std::optional<std::string> groupId;
    double borrowStartTp = 0;
    double borrowEndTp = 0;
    std::optional<std::string> installmentPrice;
    std::optional<std::string> debtLimit;
    std::optional<std::string> remark;
    double modifyTp = 0;
    int64_t syncStatus = 0;
    double timestamp = 0;

    void write(JsonWriter& w) const
    {
        w.ch('{');
        w.key("id"); w.str(id);
        w.key("title", true); w.opt_str(title);
        w.key("currency", true); w.opt_str(currency);
        w.key("status", true); w.int_val(status);
        w.key("archived", true); w.bool_val(archived);
        w.key("hidden", true); w.bool_val(hidden);
        w.key("noUsedToRecord", true); w.bool_val(noUsedToRecord);
        w.key("isNoCount", true); w.bool_val(isNoCount);
        w.key("isHiddenCount", true); w.bool_val(isHiddenCount);
        w.key("accountType", true); w.int_val(accountType);
        w.key("depositType", true); w.int_val(depositType);
        w.key("rawPrice", true); w.opt_str(rawPrice);
        w.key("preferBookKey", true); w.opt_str(preferBookKey);
        w.key("classifyName", true); w.opt_str(classifyName);
        w.key("iconColorHex", true); w.opt_str(iconColorHex);
        w.key("groupId", true); w.opt_str(groupId);
        w.key("borrowStartTp", true); w.double_val(borrowStartTp);
        w.key("borrowEndTp", true); w.double_val(borrowEndTp);
        w.key("installmentPrice", true); w.opt_str(installmentPrice);
        w.key("debtLimit", true); w.opt_str(debtLimit);
        w.key("remark", true); w.opt_str(remark);
        w.key("modifyTp", true); w.double_val(modifyTp);
        w.key("syncStatus", true); w.int_val(syncStatus);
        w.key("timestamp", true); w.double_val(timestamp);
        w.ch('}');
    }
};

struct CategoryItem {
    std::string id;
    std::optional<std::string> title;
    std::optional<std::string> bookId;
    int64_t type = 0;
    int64_t level = 0;
    std::optional<std::string> parentId;
    int64_t status = 0;
    bool deleted = false;
    bool archived = false;
    std::optional<std::string> iconName;
    int64_t iconStyle = 0;
    std::optional<std::string> iconColorHex;
    std::optional<std::string> customIconUrl;
    int64_t index = 0;
    int64_t isDefault = 0;
    double timestamp = 0;
    double modifyTp = 0;
    int64_t syncStatus = 0;

    bool active() const { return (status == 0 || status == 1) && !archived && !deleted; }

    void write(JsonWriter& w) const
    {
        w.ch('{');
        w.key("id"); w.str(id);
        w.key("title", true); w.opt_str(title);
        w.key("bookId", true); w.opt_str(bookId);
        w.key("type", true); w.int_val(type);
        w.key("level", true); w.int_val(level);
        w.key("parentId", true); w.opt_str(parentId);
        w.key("status", true); w.int_val(status);
        w.key("deleted", true); w.bool_val(deleted);
        w.key("archived", true); w.bool_val(archived);
        w.key("iconName", true); w.opt_str(iconName);
        w.key("imageName", true); w.opt_str(iconName);
        w.key("iconStyle", true); w.int_val(iconStyle);
        w.key("iconColorHex", true); w.opt_str(iconColorHex);
        w.key("customIconUrl", true); w.opt_str(customIconUrl);
        w.key("index", true); w.int_val(index);
        w.key("isDefault", true); w.int_val(isDefault);
        w.key("timestamp", true); w.double_val(timestamp);
        w.key("modifyTp", true); w.double_val(modifyTp);
        w.key("syncStatus", true); w.int_val(syncStatus);
        w.ch('}');
    }
};

struct TagItem {
    std::string id;
    std::optional<std::string> title;
    std::optional<std::string> groupId;
    int64_t index = 0;
    std::optional<std::string> colorhex;
    bool archived = false;
    int64_t status = 0;
    int64_t syncStatus = 0;
    double modifyTp = 0;
    double timestamp = 0;

    void write(JsonWriter& w) const
    {
        w.ch('{');
        w.key("id"); w.str(id);
        w.key("title", true); w.opt_str(title);
        w.key("groupId", true); w.opt_str(groupId);
        w.key("index", true); w.int_val(index);
        w.key("colorhex", true); w.opt_str(colorhex);
        w.key("archived", true); w.bool_val(archived);
        w.key("status", true); w.int_val(status);
        w.key("syncStatus", true); w.int_val(syncStatus);
        w.key("modifyTp", true); w.double_val(modifyTp);
        w.key("timestamp", true); w.double_val(timestamp);
        w.ch('}');
    }
};

struct TagGroupItem {
    std::string id;
    std::optional<std::string> title;
    int64_t index = 0;
    bool archived = false;
    int64_t status = 0;
    int64_t syncStatus = 0;
    double modifyTp = 0;
    double timestamp = 0;

    void write(JsonWriter& w) const
    {
        w.ch('{');
        w.key("id"); w.str(id);
        w.key("title", true); w.opt_str(title);
        w.key("index", true); w.int_val(index);
        w.key("archived", true); w.bool_val(archived);
        w.key("status", true); w.int_val(status);
        w.key("syncStatus", true); w.int_val(syncStatus);
        w.key("modifyTp", true); w.double_val(modifyTp);
        w.key("timestamp", true); w.double_val(timestamp);
        w.ch('}');
    }
};

struct SavingItem {
    std::string id;
    std::optional<std::string> planName, iconName, iconColorHex;
    int64_t iconStyle = 0, planType = 0, cycleType = 0;
    double startTp = 0, endTp = 0;
    std::optional<std::string> depositPrice, currency, continuousTime, targetPrice, savedPrice;
    bool enableTransfer = false;
    std::optional<std::string> startPrice, deltaPrice, relatedJson, clickjs;
    bool archived = false;
    int64_t status = 0, syncStatus = 0;
    double modifyTp = 0, timestamp = 0;

    void write(JsonWriter& w) const
    {
        w.ch('{');
        w.key("id"); w.str(id);
        w.key("planName", true); w.opt_str(planName);
        w.key("iconName", true); w.opt_str(iconName);
        w.key("iconColorHex", true); w.opt_str(iconColorHex);
        w.key("iconStyle", true); w.int_val(iconStyle);
        w.key("planType", true); w.int_val(planType);
        w.key("startTp", true); w.double_val(startTp);
        w.key("endTp", true); w.double_val(endTp);
        w.key("cycleType", true); w.int_val(cycleType);
        w.key("depositPrice", true); w.opt_str(depositPrice);
        w.key("currency", true); w.opt_str(currency);
        w.key("continuousTime", true); w.opt_str(continuousTime);
        w.key("targetPrice", true); w.opt_str(targetPrice);
        w.key("savedPrice", true); w.opt_str(savedPrice);
        w.key("enableTransfer", true); w.bool_val(enableTransfer);
        w.key("startPrice", true); w.opt_str(startPrice);
        w.key("deltaPrice", true); w.opt_str(deltaPrice);
        w.key("relatedJson", true); w.opt_str(relatedJson);
        w.key("clickjs", true); w.opt_str(clickjs);
        w.key("archived", true); w.bool_val(archived);
        w.key("status", true); w.int_val(status);
        w.key("syncStatus", true); w.int_val(syncStatus);
        w.key("modifyTp", true); w.double_val(modifyTp);
        w.key("timestamp", true); w.double_val(timestamp);
        w.ch('}');
    }
};

// --------------------------------------------------------------------------- QueryContext (lazy tables + queries)

struct QueryCtx {
    realm::Group& g;
    const realm::Schema& schema;
    realm::ConstTableRef rec_tbl;
    RecordCols rc;

    bool books_loaded = false;
    std::vector<BookItem> books_cache;
    bool cats_loaded = false;
    std::vector<CategoryItem> cats_cache;
    bool accts_loaded = false;
    std::vector<AccountItem> accts_cache;
    bool tags_loaded = false;
    std::vector<TagItem> tags_cache;
    bool tgs_loaded = false;
    std::vector<TagGroupItem> tgs_cache;

    QueryCtx(realm::Group& grp, const realm::Schema& sch)
        : g(grp), schema(sch), rec_tbl(grp.get_table("class_ICRecordModel")), rc(rec_tbl)
    {
    }

    realm::ConstTableRef tbl(const char* name) const { return g.get_table(std::string("class_") + name); }
    bool has_model(const char* name) const { return schema.find(name) != schema.end(); }

    std::optional<realm::Obj> find_by_pkey(realm::ConstTableRef t, const std::string& id, const char* dup_msg = nullptr) const
    {
        if (!t) return std::nullopt;
        realm::ColKey pk = t->get_column_key("pKey");
        if (!pk) return std::nullopt;
        realm::ObjKey ok = t->find_first_string(pk, realm::StringData(id));
        if (!ok) return std::nullopt;
        // If no search index/PK constraint, verify no duplicates if requested (real tables have PK index).
        (void)dup_msg;
        return t->get_object(ok);
    }

    const std::vector<BookItem>& all_books()
    {
        if (books_loaded) return books_cache;
        books_loaded = true;
        // Builtin default book
        BookItem def;
        def.id = "default";
        def.has_name = true;
        def.name = "default";
        def.title = "默认账本";
        def.status = 0;
        def.archived = false;
        def.type = 0;
        def.iconStyle = 0;
        def.isDefault = true;
        def.isBuiltinDefault = true;
        def.has_styleId = true;
        def.syncStatus = 1;
        if (auto st = tbl("ICMutipleBookDefaultStyleModel")) {
            auto c_pk = st->get_column_key("pKey"), c_title = st->get_column_key("title");
            auto c_st = st->get_column_key("status"), c_arch = st->get_column_key("isArchived");
            auto c_cur = st->get_column_key("currency"), c_icon = st->get_column_key("iconName");
            auto c_col = st->get_column_key("iconColorHex"), c_url = st->get_column_key("customIconUrl");
            auto c_is = st->get_column_key("iconStyle"), c_mt = st->get_column_key("modifyTp");
            auto c_ss = st->get_column_key("syncStatus"), c_ts = st->get_column_key("timestamp");
            bool found = false;
            double best_tp = -1.0;
            realm::ObjKey best_ok;
            for (const auto& obj : *st) {
                int64_t s = col_int(obj, c_st);
                if ((s != 0 && s != 1) || col_bool(obj, c_arch)) continue;
                double mt = col_dbl(obj, c_mt);
                double ts = col_dbl(obj, c_ts);
                double score = mt != 0.0 ? mt : ts;
                if (!found || score > best_tp) {
                    found = true;
                    best_tp = score;
                    best_ok = obj.get_key();
                }
            }
            if (found) {
                auto sr = st->get_object(best_ok);
                auto t = col_str(sr, c_title);
                if (t.has_value() && !t->empty()) def.title = t;
                def.archived = col_bool(sr, c_arch);
                def.currency = col_str(sr, c_cur);
                def.iconName = col_str(sr, c_icon);
                def.iconColorHex = col_str(sr, c_col);
                def.customIconUrl = col_str(sr, c_url);
                def.iconStyle = col_int(sr, c_is, 0);
                def.styleId = col_str(sr, c_pk);
                def.modifyTp = col_dbl(sr, c_mt, 0);
                def.syncStatus = col_int(sr, c_ss, 1);
                def.timestamp = col_dbl(sr, c_ts, 0);
            }
        }
        books_cache.push_back(std::move(def));
        if (auto bt = tbl("ICMutipleBookModel")) {
            auto c_pk = bt->get_column_key("pKey"), c_title = bt->get_column_key("title");
            auto c_st = bt->get_column_key("status"), c_arch = bt->get_column_key("isArchived");
            auto c_cur = bt->get_column_key("currency"), c_type = bt->get_column_key("type");
            auto c_icon = bt->get_column_key("iconName"), c_col = bt->get_column_key("iconColorHex");
            auto c_url = bt->get_column_key("customIconUrl"), c_is = bt->get_column_key("iconStyle");
            auto c_def = bt->get_column_key("isDefault"), c_mt = bt->get_column_key("modifyTp");
            auto c_ss = bt->get_column_key("syncStatus"), c_ts = bt->get_column_key("timestamp");
            for (const auto& obj : *bt) {
                BookItem b;
                b.id = col_str(obj, c_pk).value_or("");
                b.title = col_str(obj, c_title);
                b.status = col_int(obj, c_st);
                b.archived = col_bool(obj, c_arch);
                b.currency = col_str(obj, c_cur);
                b.type = col_int(obj, c_type, 0);
                b.iconName = col_str(obj, c_icon);
                b.iconColorHex = col_str(obj, c_col);
                b.customIconUrl = col_str(obj, c_url);
                b.iconStyle = col_int(obj, c_is, 0);
                b.isDefault = col_bool(obj, c_def);
                b.isBuiltinDefault = false;
                b.modifyTp = col_dbl(obj, c_mt, 0);
                b.syncStatus = col_int(obj, c_ss, 1);
                b.timestamp = col_dbl(obj, c_ts, 0);
                books_cache.push_back(std::move(b));
            }
        }
        return books_cache;
    }

    const std::vector<CategoryItem>& all_categories()
    {
        if (cats_loaded) return cats_cache;
        cats_loaded = true;
        if (auto ct = tbl("ICRecordTypeModelV2")) {
            auto c_pk = ct->get_column_key("pKey"), c_title = ct->get_column_key("title");
            auto c_bid = ct->get_column_key("bookId"), c_type = ct->get_column_key("type");
            auto c_lvl = ct->get_column_key("level"), c_par = ct->get_column_key("releatedTypePkey");
            auto c_st = ct->get_column_key("status"), c_del = ct->get_column_key("isDeleted");
            auto c_arch = ct->get_column_key("isArchived"), c_img = ct->get_column_key("imageName");
            auto c_is = ct->get_column_key("iconStyle"), c_col = ct->get_column_key("iconColorHex");
            auto c_url = ct->get_column_key("customIconUrl"), c_idx = ct->get_column_key("index");
            auto c_def = ct->get_column_key("isDefault"), c_ts = ct->get_column_key("timestamp");
            auto c_mt = ct->get_column_key("modifyTp"), c_ss = ct->get_column_key("syncStatus");
            cats_cache.reserve(ct->size());
            for (const auto& obj : *ct) {
                CategoryItem c;
                c.id = col_str(obj, c_pk).value_or("");
                c.title = col_str(obj, c_title);
                c.bookId = col_str(obj, c_bid);
                c.type = col_int(obj, c_type);
                c.level = col_int(obj, c_lvl);
                c.parentId = col_str(obj, c_par);
                c.status = col_int(obj, c_st);
                c.deleted = col_bool(obj, c_del);
                c.archived = col_bool(obj, c_arch);
                c.iconName = col_str(obj, c_img);
                c.iconStyle = col_int(obj, c_is);
                c.iconColorHex = col_str(obj, c_col);
                c.customIconUrl = col_str(obj, c_url);
                c.index = col_int(obj, c_idx);
                c.isDefault = col_int(obj, c_def);
                c.timestamp = col_dbl(obj, c_ts);
                c.modifyTp = col_dbl(obj, c_mt);
                c.syncStatus = col_int(obj, c_ss);
                cats_cache.push_back(std::move(c));
            }
        }
        return cats_cache;
    }

    AccountItem read_account(const realm::Obj& obj, realm::ConstTableRef at) const
    {
        auto c = [&](const char* n) { return at->get_column_key(n); };
        AccountItem a;
        a.id = col_str(obj, c("pKey")).value_or("");
        a.title = col_str(obj, c("accountName"));
        a.currency = col_str(obj, c("currency"));
        a.status = col_int(obj, c("status"));
        a.archived = col_bool(obj, c("isArchieve"));
        a.hidden = col_bool(obj, c("isHidden"));
        a.noUsedToRecord = col_bool(obj, c("noUsedToRecord"));
        a.isNoCount = col_bool(obj, c("isNoCount"));
        a.isHiddenCount = col_bool(obj, c("isHiddenCount"));
        a.accountType = col_int(obj, c("accountType"));
        a.depositType = col_int(obj, c("depositType"));
        a.rawPrice = col_str(obj, c("price"));
        a.preferBookKey = col_str(obj, c("preferBookKey"));
        a.classifyName = col_str(obj, c("classifyName"));
        a.iconColorHex = col_str(obj, c("iconColorHex"));
        a.groupId = col_str(obj, c("groupId"));
        a.borrowStartTp = col_dbl(obj, c("borrowStartTp"), 0.0);
        a.borrowEndTp = col_dbl(obj, c("borrowEndTp"), 0.0);
        a.installmentPrice = col_str(obj, c("installmentPrice"));
        a.debtLimit = col_str(obj, c("debtLimit"));
        auto c_rem = c("remark");
        if (!c_rem) a.remark = "";
        else a.remark = col_str(obj, c_rem);
        a.modifyTp = col_dbl(obj, c("modifyTp"));
        a.syncStatus = col_int(obj, c("syncStatus"));
        a.timestamp = col_dbl(obj, c("timestamp"));
        return a;
    }

    const std::vector<AccountItem>& all_accounts()
    {
        if (accts_loaded) return accts_cache;
        accts_loaded = true;
        if (auto at = tbl("ICAssetModel")) {
            accts_cache.reserve(at->size());
            for (const auto& obj : *at) accts_cache.push_back(read_account(obj, at));
        }
        return accts_cache;
    }

    const std::vector<TagItem>& all_tags()
    {
        if (tags_loaded) return tags_cache;
        tags_loaded = true;
        if (auto tt = tbl("ICRecordTagModel")) {
            auto c_pk = tt->get_column_key("pKey"), c_title = tt->get_column_key("title");
            auto c_gid = tt->get_column_key("groupId"), c_idx = tt->get_column_key("index");
            auto c_col = tt->get_column_key("colorhex"), c_arch = tt->get_column_key("isArchived");
            auto c_st = tt->get_column_key("status"), c_ss = tt->get_column_key("syncStatus");
            auto c_mt = tt->get_column_key("modifyTp"), c_ts = tt->get_column_key("timestamp");
            tags_cache.reserve(tt->size());
            for (const auto& obj : *tt) {
                TagItem t;
                t.id = col_str(obj, c_pk).value_or("");
                t.title = col_str(obj, c_title);
                t.groupId = col_str(obj, c_gid);
                t.index = col_int(obj, c_idx);
                t.colorhex = col_str(obj, c_col);
                t.archived = col_bool(obj, c_arch);
                t.status = col_int(obj, c_st);
                t.syncStatus = col_int(obj, c_ss);
                t.modifyTp = col_dbl(obj, c_mt);
                t.timestamp = col_dbl(obj, c_ts);
                tags_cache.push_back(std::move(t));
            }
        }
        return tags_cache;
    }

    const std::vector<TagGroupItem>& all_tag_groups()
    {
        if (tgs_loaded) return tgs_cache;
        tgs_loaded = true;
        if (auto gt = tbl("ICRecordTagGroupModel")) {
            auto c_pk = gt->get_column_key("pKey"), c_title = gt->get_column_key("title");
            auto c_idx = gt->get_column_key("index"), c_arch = gt->get_column_key("isArchived");
            auto c_st = gt->get_column_key("status"), c_ss = gt->get_column_key("syncStatus");
            auto c_mt = gt->get_column_key("modifyTp"), c_ts = gt->get_column_key("timestamp");
            tgs_cache.reserve(gt->size());
            for (const auto& obj : *gt) {
                TagGroupItem g_item;
                g_item.id = col_str(obj, c_pk).value_or("");
                g_item.title = col_str(obj, c_title);
                g_item.index = col_int(obj, c_idx);
                g_item.archived = col_bool(obj, c_arch);
                g_item.status = col_int(obj, c_st);
                g_item.syncStatus = col_int(obj, c_ss);
                g_item.modifyTp = col_dbl(obj, c_mt);
                g_item.timestamp = col_dbl(obj, c_ts);
                tgs_cache.push_back(std::move(g_item));
            }
        }
        return tgs_cache;
    }

    SavingItem read_saving(const realm::Obj& obj, realm::ConstTableRef st) const
    {
        auto c = [&](const char* n) { return st->get_column_key(n); };
        SavingItem s;
        s.id = col_str(obj, c("pKey")).value_or("");
        s.planName = col_str(obj, c("planName"));
        s.iconName = col_str(obj, c("iconName"));
        s.iconColorHex = col_str(obj, c("iconColorHex"));
        s.iconStyle = col_int(obj, c("iconStyle"));
        s.planType = col_int(obj, c("planType"));
        s.startTp = col_dbl(obj, c("startTp"));
        s.endTp = col_dbl(obj, c("endTp"));
        s.cycleType = col_int(obj, c("cycleType"));
        s.depositPrice = col_str(obj, c("depositPrice"));
        s.currency = col_str(obj, c("currency"));
        s.continuousTime = col_str(obj, c("continuousTime"));
        s.targetPrice = col_str(obj, c("targetPrice"));
        s.savedPrice = col_str(obj, c("savedPrice"));
        s.enableTransfer = col_bool(obj, c("enableTransfer"));
        s.startPrice = col_str(obj, c("startPrice"));
        s.deltaPrice = col_str(obj, c("deltaPrice"));
        s.relatedJson = col_str(obj, c("relatedJson"));
        s.clickjs = col_str(obj, c("clickjs"));
        s.archived = col_bool(obj, c("isArchived"));
        s.status = col_int(obj, c("status"));
        s.syncStatus = col_int(obj, c("syncStatus"));
        s.modifyTp = col_dbl(obj, c("modifyTp"));
        s.timestamp = col_dbl(obj, c("timestamp"));
        return s;
    }

    std::vector<SavingItem> read_all_savings() const
    {
        std::vector<SavingItem> out;
        if (auto st = tbl("ICSavingRecordModel")) {
            out.reserve(st->size());
            for (const auto& obj : *st) out.push_back(read_saving(obj, st));
        }
        return out;
    }

    const BookItem& resolve_active_book(const std::string& selector)
    {
        const auto& books = all_books();
        std::vector<const BookItem*> by_id, by_title, def;
        std::string trimmed = trim_ascii(selector);
        std::string low = ascii_lower(trimmed);
        for (const auto& b : books) {
            if (!b.active()) continue;
            if (b.id == selector) by_id.push_back(&b);
            if (b.title.has_value() && *b.title == selector) by_title.push_back(&b);
            if (b.isBuiltinDefault || b.id == "default") def.push_back(&b);
        }
        if (by_id.size() == 1) return *by_id[0];
        if (by_id.size() > 1) fail_query("AMBIGUOUS", "Multiple items match; pass the stable ID");
        if (by_title.size() == 1) return *by_title[0];
        if (by_title.size() > 1) fail_query("AMBIGUOUS", "Multiple items match; pass the stable ID");
        if ((low == "default" || trimmed == "默认账本") && def.size() == 1) return *def[0];
        fail_query("NOT_FOUND", "No matching item");
    }

    void write_books_array(JsonWriter& w)
    {
        const auto& books = all_books();
        w.ch('[');
        for (size_t i = 0; i < books.size(); ++i) {
            if (i) w.ch(',');
            books[i].write(w);
        }
        w.ch(']');
    }

    void write_categories_array(JsonWriter& w)
    {
        const auto& cats = all_categories();
        w.ch('[');
        for (size_t i = 0; i < cats.size(); ++i) {
            if (i) w.ch(',');
            cats[i].write(w);
        }
        w.ch(']');
    }

    void write_accounts_array(JsonWriter& w)
    {
        const auto& accts = all_accounts();
        w.ch('[');
        for (size_t i = 0; i < accts.size(); ++i) {
            if (i) w.ch(',');
            accts[i].write(w);
        }
        w.ch(']');
    }

    void write_tags_array(JsonWriter& w)
    {
        const auto& tags = all_tags();
        w.ch('[');
        for (size_t i = 0; i < tags.size(); ++i) {
            if (i) w.ch(',');
            tags[i].write(w);
        }
        w.ch(']');
    }

    void write_tag_groups_array(JsonWriter& w)
    {
        const auto& tgs = all_tag_groups();
        w.ch('[');
        for (size_t i = 0; i < tgs.size(); ++i) {
            if (i) w.ch(',');
            tgs[i].write(w);
        }
        w.ch(']');
    }

    void write_budget_obj(JsonWriter& w, const realm::Obj& r, realm::ConstTableRef t) const
    {
        auto c = [&](const char* n) { return t->get_column_key(n); };
        w.ch('{');
        w.key("id"); w.opt_str(col_str(r, c("pKey")));
        w.key("budgetType", true); w.int_val(col_int(r, c("budgetType")));
        w.key("year", true); w.int_val(col_int(r, c("year")));
        w.key("month", true); w.int_val(col_int(r, c("month")));
        w.key("yearForWeekOfYear", true); w.int_val(col_int(r, c("yearForWeekOfYear")));
        w.key("weekOfYear", true); w.int_val(col_int(r, c("weekOfYear")));
        w.key("budget", true); w.opt_str(col_str(r, c("budget")));
        w.key("isDefault", true); w.bool_val(col_bool(r, c("isDefault")));
        w.key("bookId", true); w.opt_str(col_str(r, c("mutipleBookPkey")));
        w.key("categoryBudgets", true); w.opt_str(col_str(r, c("categoryBudgets")));
        w.key("noCountCategory", true); w.opt_str(col_str(r, c("noCountCategory")));
        w.key("status", true); w.int_val(col_int(r, c("status")));
        w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
        w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
        w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
        w.ch('}');
    }

    void write_regular_plan_obj(JsonWriter& w, const realm::Obj& r, realm::ConstTableRef t) const
    {
        auto c = [&](const char* n) { return t->get_column_key(n); };
        w.ch('{');
        w.key("id"); w.opt_str(col_str(r, c("pKey")));
        w.key("templateId", true); w.opt_str(col_str(r, c("templateId")));
        w.key("name", true); w.opt_str(col_str(r, c("name")));
        w.key("repeatType", true); w.int_val(col_int(r, c("repeatType"), 0));
        w.key("startTimestamp", true); w.double_val(col_dbl(r, c("startTimestamp"), 0));
        w.key("endTimestamp", true); w.double_val(col_dbl(r, c("endTimestamp"), 0));
        w.key("repeatDays", true); w.opt_str(col_bin_b64(r, c("repeatDays")));
        w.key("symbol", true); w.opt_str(col_str(r, c("symbol")));
        w.key("workingTp", true); w.double_val(col_dbl(r, c("workingTp"), 0));
        w.key("price", true); w.opt_str(col_str(r, c("price")));
        w.key("accountId", true); w.opt_str(col_str(r, c("accountID")));
        w.key("currency", true); w.opt_str(col_str(r, c("currency")));
        w.key("bookId", true); w.opt_str(col_str(r, c("mutipleBookPkey")));
        w.key("categoryId", true); w.opt_str(col_str(r, c("typePkey")));
        w.key("remark", true); w.opt_str(col_str(r, c("remark")));
        w.key("categoryIconTitle", true); w.opt_str(col_str(r, c("typeIconTitle")));
        w.key("toAccountId", true); w.opt_str(col_str(r, c("toAccountID")));
        w.key("categoryIconName", true); w.opt_str(col_str(r, c("typeIconName")));
        w.key("feePrice", true); w.opt_str(col_str(r, c("feePrice")));
        w.key("feeAccountId", true); w.opt_str(col_str(r, c("feeAccountID")));
        w.key("discountPrice", true); w.opt_str(col_str(r, c("discountPrice")));
        w.key("discountAccountId", true); w.opt_str(col_str(r, c("discountAccountID")));
        w.key("isClaim", true); w.bool_val(col_bool(r, c("isClaim")));
        w.key("isNoCount", true); w.bool_val(col_bool(r, c("isNoCount")));
        w.key("isNoBudge", true); w.bool_val(col_bool(r, c("isNoBudge")));
        w.key("isArchived", true); w.bool_val(col_bool(r, c("isArchived")));
        w.key("isPaused", true); w.bool_val(col_bool(r, c("isPaused")));
        w.key("type", true); w.int_val(col_int(r, c("type"), 0));
        w.key("recordType", true); w.int_val(col_int(r, c("recordType"), 0));
        w.key("interval", true); w.int_val(col_int(r, c("interval"), 1));
        w.key("maxCount", true); w.int_val(col_int(r, c("maxCount"), 0));
        w.key("handledCount", true); w.int_val(col_int(r, c("handledCount"), 0));
        w.key("isInstallment", true); w.bool_val(col_bool(r, c("isInstallment")));
        w.key("installmentType", true); w.int_val(col_int(r, c("installmentType"), 0));
        w.key("totalInterest", true); w.opt_str(col_str(r, c("totalInterest")));
        w.key("deductType", true); w.int_val(col_int(r, c("deductType"), 0));
        w.key("remainderType", true); w.int_val(col_int(r, c("remainderType"), 0));
        w.key("roundType", true); w.int_val(col_int(r, c("roundType"), 0));
        w.key("isInterestNotOccupy", true); w.bool_val(col_bool(r, c("isInterestNotOccupy")));
        w.key("installmentFractionDigits", true); w.int_val(col_int(r, c("installmentFractionDigits"), 2));
        w.key("quotaRecoveredAmount", true); w.opt_str(col_str(r, c("quotaRecoveredAmount")));
        w.key("incluedInDebtType", true); w.int_val(col_int(r, c("incluedInDebtType"), 0));
        w.key("interestIncluedInDebtType", true); w.int_val(col_int(r, c("interestIncluedInDebtType"), 0));
        w.key("installmentPrices", true); w.opt_str(col_str(r, c("installmentPrices")));
        w.key("interestPrices", true); w.opt_str(col_str(r, c("interestPrices")));
        w.key("installmentStartTp", true); w.double_val(col_dbl(r, c("installmentStartTp"), 0));
        w.key("installmentAccountId", true); w.opt_str(col_str(r, c("installmentAccountId")));
        w.key("originRecordId", true); w.opt_str(col_str(r, c("originRecordId")));
        w.key("originalInstallmentPKey", true); w.opt_str(col_str(r, c("originalInstallmentPkey")));
        w.key("tagKeys", true); w.opt_str(col_str(r, c("tagKeys")));
        w.key("ungeneratedCount", true); w.int_val(col_int(r, c("ungeneratedCount"), 0));
        w.key("interestFractionDigits", true); w.int_val(col_int(r, c("interestFractionDigits"), 0));
        w.key("status", true); w.int_val(col_int(r, c("status"), 0));
        w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus"), 0));
        w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp"), 0));
        w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp"), 0));
        w.ch('}');
    }

    void write_template_obj(JsonWriter& w, const realm::Obj& r, realm::ConstTableRef t) const
    {
        auto c = [&](const char* n) { return t->get_column_key(n); };
        w.ch('{');
        w.key("id"); w.opt_str(col_str(r, c("pKey")));
        w.key("type", true); w.int_val(col_int(r, c("type"), 0));
        w.key("sourceType", true); w.int_val(col_int(r, c("sourceType"), 0));
        w.key("templateName", true); w.opt_str(col_str(r, c("templateName")));
        w.key("price", true); w.opt_str(col_str(r, c("price")));
        w.key("categoryIconName", true); w.opt_str(col_str(r, c("typeIconName")));
        w.key("categoryIconTitle", true); w.opt_str(col_str(r, c("typeIconTitle")));
        w.key("categoryId", true); w.opt_str(col_str(r, c("typePkey")));
        w.key("remark", true); w.opt_str(col_str(r, c("remark")));
        w.key("currency", true); w.opt_str(col_str(r, c("currency")));
        w.key("feePrice", true); w.opt_str(col_str(r, c("feePrice")));
        w.key("discountPrice", true); w.opt_str(col_str(r, c("discountPrice")));
        w.key("bookId", true); w.opt_str(col_str(r, c("mutipleBookPkey")));
        w.key("accountId", true); w.opt_str(col_str(r, c("accountID")));
        w.key("fromAccountId", true); w.opt_str(col_str(r, c("fromAccountID")));
        w.key("toAccountId", true); w.opt_str(col_str(r, c("toAccountID")));
        w.key("recordArchivedString", true); w.opt_str(col_str(r, c("recordArchivedString")));
        w.key("canClaim", true); w.bool_val(col_bool(r, c("canClaim")));
        w.key("index", true); w.int_val(col_int(r, c("index"), 0));
        w.key("isHidden", true); w.bool_val(col_bool(r, c("isHidden")));
        w.key("status", true); w.int_val(col_int(r, c("status"), 0));
        w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus"), 0));
        w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp"), 0));
        w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp"), 0));
        w.ch('}');
    }

    void write_asset_group_obj(JsonWriter& w, const realm::Obj& r, realm::ConstTableRef t) const
    {
        auto c = [&](const char* n) { return t->get_column_key(n); };
        w.ch('{');
        w.key("id"); w.opt_str(col_str(r, c("pKey")));
        w.key("title", true); w.opt_str(col_str(r, c("title")));
        w.key("bookId", true); w.opt_str(col_str(r, c("bookId")));
        w.key("isCommon", true); w.bool_val(col_bool(r, c("isCommon")));
        w.key("status", true); w.int_val(col_int(r, c("status")));
        w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
        w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
        w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
        w.ch('}');
    }

    void write_sort_row_obj(JsonWriter& w, const realm::Obj& r, realm::ConstTableRef t) const
    {
        auto c = [&](const char* n) { return t->get_column_key(n); };
        auto pk = col_str(r, c("pKey"));
        w.ch('{');
        w.key("id"); w.opt_str(pk);
        w.key("pKey", true); w.opt_str(pk);
        w.key("modelType", true); w.int_val(col_int(r, c("modelType")));
        w.key("status", true); w.int_val(col_int(r, c("status")));
        w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
        w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
        w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
        w.key("accountIDs", true); w.opt_str(col_bin_b64(r, c("accountIDs")));
        w.key("bookAccountIDsJson", true); w.opt_str(col_bin_b64(r, c("bookAccountIDsJson")));
        w.ch('}');
    }

    bool write_currency_rates(JsonWriter& w, bool required) const
    {
        auto ct = tbl("ICCurrencyModel");
        if (!ct) {
            if (required) fail_query("READER_FAILED", "currency table missing");
            w.null_val();
            return false;
        }
        auto c_id = ct->get_column_key("identifier"), c_rates = ct->get_column_key("defaultRates");
        auto c_ts = ct->get_column_key("timestamp"), c_pk = ct->get_column_key("pKey");
        bool found = false;
        double best_ts = -1.0;
        std::string best_pk, best_rates;
        for (const auto& obj : *ct) {
            auto ident = col_str(obj, c_id);
            auto dr = col_str(obj, c_rates);
            if (!ident.has_value() || *ident != "CNY" || !dr.has_value() || dr->empty()) continue;
            double ts = col_dbl(obj, c_ts, 0.0);
            if (!found || ts >= best_ts) {
                found = true;
                best_ts = ts;
                best_pk = col_str(obj, c_pk).value_or("");
                best_rates = *dr;
            }
        }
        if (!found) {
            if (required) fail_query("READER_FAILED", "CNY default rates are unavailable");
            w.null_val();
            return false;
        }
        JsonVal parsed;
        try {
            parsed = parse_json(best_rates);
        }
        catch (...) {
            if (required) fail_query("READER_FAILED", "CNY defaultRates is not valid JSON");
            w.null_val();
            return false;
        }
        if (parsed.kind != JsonVal::OBJ) {
            if (required) fail_query("READER_FAILED", "CNY defaultRates is not an object");
            w.null_val();
            return false;
        }
        w.ch('{');
        w.key("base"); w.str("CNY");
        w.key("rates", true); w.json_val(parsed);
        w.key("sourceModelId", true); w.str(best_pk);
        w.key("sourceTimestamp", true); w.double_val(best_ts);
        w.ch('}');
        return true;
    }

    // Helper: extract string values from a JSON object string (used for saving.relatedJson)
    static void collect_json_obj_string_values(const std::optional<std::string>& raw, std::vector<std::string>& out,
                                               std::unordered_set<std::string>& seen)
    {
        if (!raw.has_value() || raw->empty()) return;
        try {
            JsonVal parsed = parse_json(*raw);
            if (parsed.kind == JsonVal::OBJ) {
                for (const auto& [k, v] : parsed.obj) {
                    if (v.kind == JsonVal::STR && !v.str.empty() && seen.insert(v.str).second) {
                        out.push_back(v.str);
                    }
                }
            }
        }
        catch (...) {
            // preserve malformed JSON raw
        }
    }

    void write_touch_record(JsonWriter& w, const std::string& account_id) const
    {
        struct Cand { double ts; std::string pk; realm::ObjKey ok; };
        std::vector<Cand> rel;
        for (const auto& r : *rec_tbl) {
            int64_t st = col_int(r, rc.status);
            if (st != 0 && st != 1) continue;
            auto a = col_str(r, rc.accountID);
            auto f = col_str(r, rc.fromAccountID);
            auto t = col_str(r, rc.toAccountID);
            if ((a && *a == account_id) || (f && *f == account_id) || (t && *t == account_id)) {
                if (col_int(r, rc.type) == 2) continue;
                auto pr = col_str(r, rc.price);
                if (!pr.has_value()) continue;
                rel.push_back({col_dbl(r, rc.timestamp), col_str(r, rc.pKey).value_or(""), r.get_key()});
            }
        }
        if (rel.empty()) {
            w.null_val();
            return;
        }
        auto best = std::min_element(rel.begin(), rel.end(), [](const Cand& x, const Cand& y) {
            if (x.ts != y.ts) return x.ts > y.ts;
            return x.pk < y.pk;
        });
        auto r = rec_tbl->get_object(best->ok);
        w.ch('{');
        w.key("id"); w.opt_str(col_str(r, rc.pKey));
        w.key("price", true); w.opt_str(col_str(r, rc.price));
        w.key("modifyTp", true); w.double_val(col_dbl(r, rc.modifyTp));
        w.key("syncStatus", true); w.int_val(col_int(r, rc.syncStatus));
        w.key("status", true); w.int_val(col_int(r, rc.status));
        w.ch('}');
    }

    void write_anchors_array(JsonWriter& w, const std::string& account_id, size_t limit) const
    {
        struct Cand { double ts; std::string pk; realm::ObjKey ok; };
        std::vector<Cand> rows;
        for (const auto& r : *rec_tbl) {
            if (col_int(r, rc.type) != 2) continue;
            auto a = col_str(r, rc.accountID);
            if (a && *a == account_id) {
                rows.push_back({col_dbl(r, rc.timestamp), col_str(r, rc.pKey).value_or(""), r.get_key()});
            }
        }
        std::sort(rows.begin(), rows.end(), [](const Cand& x, const Cand& y) {
            if (x.ts != y.ts) return x.ts > y.ts;
            return x.pk < y.pk;
        });
        size_t n = std::min(rows.size(), limit);
        w.ch('[');
        for (size_t i = 0; i < n; ++i) {
            if (i) w.ch(',');
            rc.write_record(w, rec_tbl->get_object(rows[i].ok), true);
        }
        w.ch(']');
    }

    // ----------------------------------------------------------------------- action dispatcher

    void execute(const JsonVal& req, JsonWriter& w)
    {
        const std::string& action = req.get("action")->str;

        if (action == "doctor") {
            w.ch('{');
            w.key("realmReadable"); w.bool_val(true);
            w.key("realmVersion", true); w.str("13.22.0 (native)");
            w.key("nodeVersion", true); w.null_val();
            w.key("readerEngine", true); w.str("native");
            w.key("modelsCount", true); w.uint_val(schema.size());
            w.ch('}');
            return;
        }

        if (action == "books") {
            bool inc_arch = req.get("includeArchived") && req.get("includeArchived")->b;
            const auto& books = all_books();
            w.ch('{');
            w.key("items");
            w.ch('[');
            bool first = true;
            for (const auto& b : books) {
                if (!(inc_arch ? b.active_status() : b.active())) continue;
                if (!first) w.ch(',');
                first = false;
                b.write(w);
            }
            w.ch(']');
            w.ch('}');
            return;
        }

        if (action == "budgets") {
            w.ch('{');
            w.key("items");
            w.ch('[');
            if (auto bt = tbl("ICBudgetModel")) {
                bool first = true;
                for (const auto& r : *bt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_budget_obj(w, r, bt);
                }
            }
            w.ch(']');
            w.key("books", true); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.ch('}');
            return;
        }

        if (action == "accounts") {
            bool inc_inact = req.get("includeInactive") && req.get("includeInactive")->b;
            const JsonVal* cv = req.get("currency");
            const auto& accts = all_accounts();
            w.ch('{');
            w.key("items");
            w.ch('[');
            bool first = true;
            for (const auto& a : accts) {
                if (!inc_inact && !(a.status == 1 && !a.archived && !a.hidden)) continue;
                if (cv && (!a.currency.has_value() || *a.currency != cv->str)) continue;
                if (!first) w.ch(',');
                first = false;
                a.write(w);
            }
            w.ch(']');
            w.ch('}');
            return;
        }

        if (action == "assetGroups") {
            w.ch('{');
            w.key("items");
            w.ch('[');
            if (auto agt = tbl("ICAssetGroupModel")) {
                bool first = true;
                for (const auto& r : *agt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_asset_group_obj(w, r, agt);
                }
            }
            w.ch(']');
            w.ch('}');
            return;
        }

        if (action == "categories") {
            std::string target_book_id = req.has("book")
                ? resolve_active_book(req.get("book")->str).id
                : req.get("bookId")->str;
            const auto& cats = all_categories();
            w.ch('{');
            w.key("items");
            w.ch('[');
            bool first = true;
            for (const auto& c : cats) {
                if (!c.active()) continue;
                bool match = (target_book_id == "default")
                    ? (!c.bookId.has_value() || c.bookId->empty())
                    : (c.bookId.has_value() && *c.bookId == target_book_id);
                if (!match) continue;
                if (!first) w.ch(',');
                first = false;
                c.write(w);
            }
            w.ch(']');
            w.ch('}');
            return;
        }

        if (action == "records") {
            bool all_books_flag = req.get("allBooks") && req.get("allBooks")->b;
            std::string target_book_id;
            if (!all_books_flag) {
                target_book_id = req.has("book")
                    ? resolve_active_book(req.get("book")->str).id
                    : req.get("bookId")->str;
            }
            const JsonVal* cv = req.get("currency");
            const JsonVal* fv = req.get("fromEpochMs");
            const JsonVal* tv = req.get("toEpochMs");
            bool has_from = fv && fv->kind == JsonVal::NUM;
            bool has_to = tv && tv->kind == JsonVal::NUM;
            double from_ms = has_from ? fv->num : 0.0;
            double to_ms = has_to ? tv->num : 0.0;
            size_t limit = static_cast<size_t>(req.get("limit")->inum);
            size_t offset = static_cast<size_t>(req.get("offset")->inum);

            struct RowRef { double ts; std::string pk; realm::ObjKey ok; };
            std::vector<RowRef> matched;
            matched.reserve(256);
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                if (!all_books_flag) {
                    auto bk = col_str(r, rc.mutipleBookPkey);
                    if (target_book_id == "default") {
                        if (bk.has_value() && !bk->empty()) continue;
                    }
                    else {
                        if (!bk.has_value() || *bk != target_book_id) continue;
                    }
                }
                if (cv) {
                    auto cur = col_str(r, rc.currency);
                    if (!cur.has_value() || *cur != cv->str) continue;
                }
                double ts = col_dbl(r, rc.timestamp);
                if (has_from && ts < from_ms) continue;
                if (has_to && ts >= to_ms) continue;
                matched.push_back({ts, col_str(r, rc.pKey).value_or(""), r.get_key()});
            }
            std::sort(matched.begin(), matched.end(), [](const RowRef& a, const RowRef& b) {
                if (a.ts != b.ts) return a.ts > b.ts;
                return a.pk < b.pk;
            });
            w.ch('{');
            w.key("items");
            w.ch('[');
            size_t end = std::min(matched.size(), offset + limit);
            for (size_t i = offset; i < end; ++i) {
                if (i > offset) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(matched[i].ok), false);
            }
            w.ch(']');
            w.key("total", true); w.uint_val(matched.size());
            w.key("offset", true); w.uint_val(offset);
            w.key("limit", true); w.uint_val(limit);
            if (req.has("book")) {
                w.key("resolvedBookId", true); w.str(target_book_id);
            }
            w.ch('}');
            return;
        }

        if (action == "tags") {
            const auto& tags_raw = all_tags();
            const auto& groups_raw = all_tag_groups();
            std::unordered_set<std::string> tag_ids;
            std::unordered_map<std::string, size_t> tag_order, group_order;
            std::unordered_map<std::string, const TagGroupItem*> group_by_id;
            for (size_t i = 0; i < tags_raw.size(); ++i) {
                tag_ids.insert(tags_raw[i].id);
                tag_order[tags_raw[i].id] = i;
            }
            for (size_t i = 0; i < groups_raw.size(); ++i) {
                group_order[groups_raw[i].id] = i;
                group_by_id[groups_raw[i].id] = &groups_raw[i];
            }

            std::unordered_map<std::string, int64_t> usage, tpl_usage;
            std::map<std::string, int64_t> dangling_counts;
            int64_t tagged_records = 0, multi_tag_records = 0, malformed_records = 0, leading_hash_records = 0;
            int64_t dangling_rec_count = 0, dangling_occ = 0, tpl_tagged = 0;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto raw = col_str(r, rc.tagKeys);
                if (!raw.has_value() || raw->empty()) continue;
                ++tagged_records;
                if ((*raw)[0] == '#') ++leading_hash_records;
                auto tokens = split_char(*raw, '#', false);
                std::vector<std::string> non_empty;
                bool malformed = false;
                for (const auto& tok : tokens) {
                    if (!is_uuid_upper(tok)) malformed = true;
                    if (!tok.empty()) non_empty.push_back(tok);
                }
                if (malformed) ++malformed_records;
                if (non_empty.size() > 1) ++multi_tag_records;
                std::unordered_set<std::string> seen;
                bool has_dangling = false;
                for (const auto& tok : non_empty) {
                    if (!tag_ids.count(tok)) {
                        ++dangling_occ;
                        dangling_counts[tok]++;
                        has_dangling = true;
                        continue;
                    }
                    if (seen.insert(tok).second) usage[tok]++;
                }
                if (has_dangling) ++dangling_rec_count;
            }
            if (auto pt = tbl("PSRegularAccountingModel")) {
                auto c_tk = pt->get_column_key("tagKeys");
                for (const auto& r : *pt) {
                    auto raw = col_str(r, c_tk);
                    if (!raw.has_value() || raw->empty()) continue;
                    ++tpl_tagged;
                    std::unordered_set<std::string> uniq;
                    for (const auto& tok : split_char(*raw, '#', true)) {
                        if (uniq.insert(tok).second) tpl_usage[tok]++;
                    }
                }
            }

            std::unordered_map<std::string, std::pair<int64_t, int64_t>> group_counts; // (total, active)
            int64_t active_tags = 0, archived_tags = 0, ungrouped_tags = 0, active_ungrouped = 0;
            for (const auto& t : tags_raw) {
                if (t.archived) ++archived_tags; else ++active_tags;
                if (!t.groupId.has_value() || t.groupId->empty()) {
                    ++ungrouped_tags;
                    if (!t.archived) ++active_ungrouped;
                }
                else {
                    auto& gc = group_counts[*t.groupId];
                    gc.first++;
                    if (!t.archived) gc.second++;
                }
            }
            int64_t active_groups = 0, archived_groups = 0;
            for (const auto& gr : groups_raw) {
                if (gr.archived) ++archived_groups; else ++active_groups;
            }

            std::vector<const TagGroupItem*> sorted_groups;
            for (const auto& gr : groups_raw) sorted_groups.push_back(&gr);
            std::sort(sorted_groups.begin(), sorted_groups.end(), [&](const TagGroupItem* a, const TagGroupItem* b) {
                if (a->index != b->index) return a->index < b->index;
                return group_order[a->id] < group_order[b->id];
            });
            std::vector<const TagItem*> sorted_tags;
            for (const auto& t : tags_raw) sorted_tags.push_back(&t);
            std::sort(sorted_tags.begin(), sorted_tags.end(), [&](const TagItem* a, const TagItem* b) {
                if (a->index != b->index) return a->index < b->index;
                return tag_order[a->id] < tag_order[b->id];
            });

            w.ch('{');
            w.key("groups");
            w.ch('[');
            for (size_t i = 0; i < sorted_groups.size(); ++i) {
                if (i) w.ch(',');
                const auto& gr = *sorted_groups[i];
                auto gc = group_counts[gr.id];
                w.ch('{');
                w.key("id"); w.str(gr.id);
                w.key("title", true); w.opt_str(gr.title);
                w.key("index", true); w.int_val(gr.index);
                w.key("archived", true); w.bool_val(gr.archived);
                w.key("status", true); w.int_val(gr.status);
                w.key("syncStatus", true); w.int_val(gr.syncStatus);
                w.key("modifyTp", true); w.double_val(gr.modifyTp);
                w.key("timestamp", true); w.double_val(gr.timestamp);
                w.key("tagCount", true); w.int_val(gc.first);
                w.key("activeTagCount", true); w.int_val(gc.second);
                w.ch('}');
            }
            w.ch(']');
            w.key("tags", true);
            w.ch('[');
            for (size_t i = 0; i < sorted_tags.size(); ++i) {
                if (i) w.ch(',');
                const auto& t = *sorted_tags[i];
                int64_t u = usage[t.id];
                int64_t tu = tpl_usage[t.id];
                w.ch('{');
                w.key("id"); w.str(t.id);
                w.key("title", true); w.opt_str(t.title);
                w.key("groupId", true); w.opt_str(t.groupId);
                w.key("index", true); w.int_val(t.index);
                w.key("colorhex", true); w.opt_str(t.colorhex);
                w.key("archived", true); w.bool_val(t.archived);
                w.key("status", true); w.int_val(t.status);
                w.key("syncStatus", true); w.int_val(t.syncStatus);
                w.key("modifyTp", true); w.double_val(t.modifyTp);
                w.key("timestamp", true); w.double_val(t.timestamp);
                w.key("groupTitle", true);
                if (t.groupId.has_value() && !t.groupId->empty() && group_by_id.count(*t.groupId)) {
                    w.opt_str(group_by_id[*t.groupId]->title);
                }
                else {
                    w.null_val();
                }
                w.key("usageCount", true); w.int_val(u);
                w.key("usageActiveCount", true); w.int_val(u);
                w.key("templateUsageCount", true); w.int_val(tu);
                w.ch('}');
            }
            w.ch(']');
            w.key("dangling", true);
            w.ch('{');
            w.key("pKeyCount"); w.uint_val(dangling_counts.size());
            w.key("distinctPKeys", true); w.uint_val(dangling_counts.size());
            w.key("recordCount", true); w.int_val(dangling_rec_count);
            w.key("occurrences", true); w.int_val(dangling_occ);
            w.key("pKeys", true);
            w.ch('[');
            bool first_dk = true;
            for (const auto& [dk, _] : dangling_counts) {
                if (!first_dk) w.ch(',');
                first_dk = false;
                w.str(dk);
            }
            w.ch(']');
            w.key("counts", true);
            w.ch('{');
            bool first_dc = true;
            for (const auto& [dk, cnt] : dangling_counts) {
                w.key_str(dk, !first_dc);
                first_dc = false;
                w.int_val(cnt);
            }
            w.ch('}');
            w.ch('}');
            w.key("summary", true);
            w.ch('{');
            w.key("totalTags"); w.uint_val(tags_raw.size());
            w.key("activeTags", true); w.int_val(active_tags);
            w.key("archivedTags", true); w.int_val(archived_tags);
            w.key("ungroupedTags", true); w.int_val(ungrouped_tags);
            w.key("activeUngroupedTags", true); w.int_val(active_ungrouped);
            w.key("totalGroups", true); w.uint_val(groups_raw.size());
            w.key("activeGroups", true); w.int_val(active_groups);
            w.key("archivedGroups", true); w.int_val(archived_groups);
            w.key("taggedRecords", true); w.int_val(tagged_records);
            w.key("multiTagRecords", true); w.int_val(multi_tag_records);
            w.key("malformedTagKeysRecords", true); w.int_val(malformed_records);
            w.key("leadingHashRecords", true); w.int_val(leading_hash_records);
            w.key("danglingPKeys", true); w.uint_val(dangling_counts.size());
            w.key("danglingRecordCount", true); w.int_val(dangling_rec_count);
            w.key("danglingOccurrences", true); w.int_val(dangling_occ);
            w.key("templateTaggedRecords", true); w.int_val(tpl_tagged);
            w.ch('}');
            w.ch('}');
            return;
        }

        if (action == "savings") {
            auto savings = read_all_savings();
            std::vector<std::string> rel_ids;
            std::unordered_set<std::string> rel_seen;
            for (const auto& s : savings) collect_json_obj_string_values(s.relatedJson, rel_ids, rel_seen);
            w.ch('{');
            w.key("items");
            w.ch('[');
            for (size_t i = 0; i < savings.size(); ++i) {
                if (i) w.ch(',');
                savings[i].write(w);
            }
            w.ch(']');
            w.key("relatedRecords", true);
            w.ch('{');
            bool first = true;
            for (const auto& rid : rel_ids) {
                if (auto obj = find_by_pkey(rec_tbl, rid)) {
                    w.key_str(rid, !first);
                    first = false;
                    rc.write_record(w, *obj, true);
                }
            }
            w.ch('}');
            w.key("accounts", true); write_accounts_array(w);
            w.ch('}');
            return;
        }

        if (action == "debts") {
            const auto& accts = all_accounts();
            std::vector<const AccountItem*> debt_accts;
            std::unordered_set<std::string> debt_ids;
            for (const auto& a : accts) {
                if (a.accountType == 2) {
                    debt_accts.push_back(&a);
                    debt_ids.insert(a.id);
                }
            }
            struct RowRef { double ts; std::string pk; realm::ObjKey ok; };
            std::vector<RowRef> matched;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto a = col_str(r, rc.accountID);
                auto f = col_str(r, rc.fromAccountID);
                auto t = col_str(r, rc.toAccountID);
                if ((a && debt_ids.count(*a)) || (f && debt_ids.count(*f)) || (t && debt_ids.count(*t))) {
                    matched.push_back({col_dbl(r, rc.timestamp), col_str(r, rc.pKey).value_or(""), r.get_key()});
                }
            }
            std::sort(matched.begin(), matched.end(), [](const RowRef& x, const RowRef& y) {
                if (x.ts != y.ts) return x.ts > y.ts;
                return x.pk < y.pk;
            });
            w.ch('{');
            w.key("accounts");
            w.ch('[');
            for (size_t i = 0; i < debt_accts.size(); ++i) {
                if (i) w.ch(',');
                debt_accts[i]->write(w);
            }
            w.ch(']');
            w.key("allAccounts", true); write_accounts_array(w);
            w.key("records", true);
            w.ch('[');
            for (size_t i = 0; i < matched.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(matched[i].ok), true);
            }
            w.ch(']');
            w.ch('}');
            return;
        }

        if (action == "catalog") {
            w.ch('{');
            w.key("books"); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.key("accounts", true); write_accounts_array(w);
            w.ch('}');
            return;
        }

        if (action == "finance") {
            double from_ms = req.get("fromEpochMs")->num;
            double to_ms = req.get("toEpochMs")->num;
            struct RowRef { double ts; std::string pk; realm::ObjKey ok; };
            std::vector<RowRef> matched;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                double ts = col_dbl(r, rc.timestamp);
                if (ts < from_ms || ts >= to_ms) continue;
                matched.push_back({ts, col_str(r, rc.pKey).value_or(""), r.get_key()});
            }
            if (matched.size() > 100000) {
                fail_query("INVALID_QUERY", "Finance export exceeds 100000 records; narrow the date range");
            }
            std::sort(matched.begin(), matched.end(), [](const RowRef& a, const RowRef& b) {
                if (a.ts != b.ts) return a.ts > b.ts;
                return a.pk < b.pk;
            });
            w.ch('{');
            w.key("books"); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.key("accounts", true); write_accounts_array(w);
            w.key("records", true);
            w.ch('[');
            for (size_t i = 0; i < matched.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(matched[i].ok), true);
            }
            w.ch(']');
            w.key("total", true); w.uint_val(matched.size());
            w.ch('}');
            return;
        }

        if (action == "fullAudit") {
            struct RowRef { double ts; std::string pk; realm::ObjKey ok; };
            std::vector<RowRef> matched;
            matched.reserve(rec_tbl->size());
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                matched.push_back({col_dbl(r, rc.timestamp), col_str(r, rc.pKey).value_or(""), r.get_key()});
            }
            if (matched.size() > 200000) {
                fail_query("INVALID_QUERY", "fullAudit exceeds 200000 active records");
            }
            std::sort(matched.begin(), matched.end(), [](const RowRef& a, const RowRef& b) {
                if (a.ts != b.ts) return a.ts < b.ts;
                return a.pk < b.pk;
            });
            w.out.reserve(matched.size() * 1400 + 65536);
            w.ch('{');
            w.key("books"); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.key("accounts", true); write_accounts_array(w);
            w.key("tags", true); write_tags_array(w);
            w.key("tagGroups", true); write_tag_groups_array(w);
            w.key("regularPlans", true);
            w.ch('[');
            if (auto pt = tbl("PSRegularAccountingModel")) {
                bool first = true;
                for (const auto& r : *pt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_regular_plan_obj(w, r, pt);
                }
            }
            w.ch(']');
            w.key("templates", true);
            w.ch('[');
            if (auto tt = tbl("ICTempleteModel")) {
                bool first = true;
                for (const auto& r : *tt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_template_obj(w, r, tt);
                }
            }
            w.ch(']');
            w.key("budgets", true);
            w.ch('[');
            if (auto bt = tbl("ICBudgetModel")) {
                bool first = true;
                for (const auto& r : *bt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_budget_obj(w, r, bt);
                }
            }
            w.ch(']');
            w.key("savings", true);
            auto savings = read_all_savings();
            w.ch('[');
            for (size_t i = 0; i < savings.size(); ++i) {
                if (i) w.ch(',');
                savings[i].write(w);
            }
            w.ch(']');
            w.key("currencyRates", true); write_currency_rates(w, false);
            w.key("records", true);
            w.ch('[');
            for (size_t i = 0; i < matched.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(matched[i].ok), true);
            }
            w.ch(']');
            w.key("total", true); w.uint_val(matched.size());
            w.ch('}');
            return;
        }

        if (action == "regularPlans") {
            w.ch('{');
            w.key("items");
            w.ch('[');
            if (auto pt = tbl("PSRegularAccountingModel")) {
                bool first = true;
                for (const auto& r : *pt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_regular_plan_obj(w, r, pt);
                }
            }
            w.ch(']');
            w.key("installmentRecords", true);
            w.ch('[');
            bool first_ir = true;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto ipk = col_str(r, rc.installmentPKey);
                int64_t tp = col_int(r, rc.type);
                int64_t tt = col_int(r, rc.transferType);
                if ((ipk.has_value() && !ipk->empty()) || (tp == 3 && (tt == 4 || tt == 5 || tt == 6))) {
                    if (!first_ir) w.ch(',');
                    first_ir = false;
                    rc.write_record(w, r, true);
                }
            }
            w.ch(']');
            w.key("books", true); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.key("accounts", true); write_accounts_array(w);
            w.key("tags", true); write_tags_array(w);
            w.ch('}');
            return;
        }

        if (action == "templates") {
            w.ch('{');
            w.key("items");
            w.ch('[');
            if (auto tt = tbl("ICTempleteModel")) {
                bool first = true;
                for (const auto& r : *tt) {
                    if (!first) w.ch(',');
                    first = false;
                    write_template_obj(w, r, tt);
                }
            }
            w.ch(']');
            w.key("books", true); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.key("accounts", true); write_accounts_array(w);
            w.ch('}');
            return;
        }

        if (action == "images") {
            w.ch('{');
            w.key("imageModels");
            w.ch('[');
            if (auto it = tbl("ICImageRecordModel")) {
                auto c_pk = it->get_column_key("pKey"), c_data = it->get_column_key("imageData");
                auto c_st = it->get_column_key("status"), c_ss = it->get_column_key("syncStatus");
                auto c_mt = it->get_column_key("modifyTp"), c_ts = it->get_column_key("timestamp");
                bool first = true;
                for (const auto& r : *it) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c_pk));
                    w.key("imageByteLength", true); w.uint_val(col_bin_len(r, c_data));
                    w.key("status", true); w.int_val(col_int(r, c_st));
                    w.key("syncStatus", true); w.int_val(col_int(r, c_ss));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c_mt));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c_ts));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.key("records", true);
            w.ch('[');
            bool first_r = true;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto ik = col_str(r, rc.imageKeys);
                bool has_keys = ik.has_value() && !trim_ascii(*ik).empty();
                bool has_data = col_bin_len(r, rc.images) > 0;
                if (has_keys || has_data) {
                    if (!first_r) w.ch(',');
                    first_r = false;
                    rc.write_record(w, r, true);
                }
            }
            w.ch(']');
            w.key("books", true); write_books_array(w);
            w.key("categories", true); write_categories_array(w);
            w.key("accounts", true); write_accounts_array(w);
            w.ch('}');
            return;
        }

        if (action == "systemTables") {
            w.ch('{');
            w.key("tableCounts");
            w.ch('[');
            bool first_tc = true;
            for (const auto& os_item : schema) {
                auto t = tbl(os_item.name.c_str());
                if (!first_tc) w.ch(',');
                first_tc = false;
                w.ch('{');
                w.key("name"); w.str(os_item.name);
                w.key("rows", true); w.uint_val(t ? t->size() : 0);
                w.ch('}');
            }
            w.ch(']');
            w.key("users", true);
            w.ch('[');
            if (auto t = tbl("ICUserModel")) {
                auto c = [&](const char* n) { return t->get_column_key(n); };
                bool first = true;
                for (const auto& r : *t) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("userName", true); w.opt_str(col_str(r, c("userName")));
                    w.key("url", true); w.opt_str(col_str(r, c("url")));
                    w.key("hasAvatarData", true); w.bool_val(col_bin_len(r, c("userImageData")) > 0);
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.key("vipMemberships", true);
            w.ch('[');
            if (auto t = tbl("ICVipMembershipModel")) {
                auto c = [&](const char* n) { return t->get_column_key(n); };
                bool first = true;
                for (const auto& r : *t) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("isLifetimeVIP", true); w.bool_val(col_bool(r, c("isLifetimeVIP")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.key("defaultStyles", true);
            w.ch('[');
            if (auto t = tbl("ICMutipleBookDefaultStyleModel")) {
                auto c = [&](const char* n) { return t->get_column_key(n); };
                bool first = true;
                for (const auto& r : *t) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("title", true); w.opt_str(col_str(r, c("title")));
                    w.key("iconName", true); w.opt_str(col_str(r, c("iconName")));
                    w.key("iconColorHex", true); w.opt_str(col_str(r, c("iconColorHex")));
                    w.key("customIconUrl", true); w.opt_str(col_str(r, c("customIconUrl")));
                    w.key("iconStyle", true); w.int_val(col_int(r, c("iconStyle")));
                    w.key("isArchived", true); w.bool_val(col_bool(r, c("isArchived")));
                    w.key("currency", true); w.opt_str(col_str(r, c("currency")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.key("userDefaults", true);
            w.ch('[');
            if (auto t = tbl("ICUserDefaultSyncModel")) {
                auto c = [&](const char* n) { return t->get_column_key(n); };
                bool first = true;
                for (const auto& r : *t) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("value", true); w.opt_str(col_str(r, c("value")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.key("icloudBackups", true);
            w.ch('[');
            if (auto t = tbl("ICICloudDataModel")) {
                auto c = [&](const char* n) { return t->get_column_key(n); };
                bool first = true;
                for (const auto& r : *t) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("device", true); w.opt_str(col_str(r, c("device")));
                    w.key("isManual", true); w.bool_val(col_bool(r, c("isManual")));
                    w.key("isRemote", true); w.bool_val(col_bool(r, c("isRemote")));
                    w.key("recordCount", true); w.int_val(col_int(r, c("recordCount")));
                    w.key("assetCount", true); w.int_val(col_int(r, c("assetCount")));
                    w.key("bookCount", true); w.int_val(col_int(r, c("bookCount")));
                    w.key("localFileSize", true); w.double_val(col_dbl(r, c("localFileSize")));
                    w.key("localFilePath", true); w.opt_str(col_str(r, c("localFilePath")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.key("importHistory", true);
            w.ch('[');
            if (auto t = tbl("ICImportHistoryModel")) {
                auto c = [&](const char* n) { return t->get_column_key(n); };
                bool first = true;
                for (const auto& r : *t) {
                    if (!first) w.ch(',');
                    first = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("sourceType", true); w.int_val(col_int(r, c("sourceType")));
                    w.key("recordCount", true); w.int_val(col_int(r, c("recordCount")));
                    w.key("fileName", true); w.opt_str(col_str(r, c("fileName")));
                    w.key("isJustKey", true); w.bool_val(col_bool(r, c("isJustKey")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("syncStatus", true); w.int_val(col_int(r, c("syncStatus")));
                    w.key("modifyTp", true); w.double_val(col_dbl(r, c("modifyTp")));
                    w.key("timestamp", true); w.double_val(col_dbl(r, c("timestamp")));
                    w.ch('}');
                }
            }
            w.ch(']');
            w.ch('}');
            return;
        }

        if (action == "context") {
            const auto& books = all_books();
            const auto& cats = all_categories();
            const std::string& sel = (req.has("book") && !req.get("book")->str.empty())
                ? req.get("book")->str
                : req.get("bookId")->str;
            const std::string& marker = req.get("marker")->str;
            std::vector<const BookItem*> by_id, by_title, def;
            std::string low = ascii_lower(sel);
            for (const auto& b : books) {
                if (!b.active()) continue;
                if (b.id == sel) by_id.push_back(&b);
                if (b.title.has_value() && *b.title == sel) by_title.push_back(&b);
                if (b.isBuiltinDefault || b.id == "default") def.push_back(&b);
            }
            const BookItem* selected = nullptr;
            if (!by_id.empty()) { if (by_id.size() == 1) selected = by_id[0]; }
            else if (!by_title.empty()) { if (by_title.size() == 1) selected = by_title[0]; }
            else if ((low == "default" || sel == "默认账本") && def.size() == 1) selected = def[0];

            std::string marker_nl = marker + "\n";
            std::vector<realm::ObjKey> matches;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto rm = col_str(r, rc.remark);
                if (rm && (*rm == marker || rm->rfind(marker_nl, 0) == 0)) {
                    matches.push_back(r.get_key());
                }
            }
            w.ch('{');
            w.key("books"); write_books_array(w);
            w.key("categories", true);
            w.ch('[');
            if (selected) {
                bool first = true;
                bool is_def = selected->isBuiltinDefault || selected->id == "default";
                for (const auto& c : cats) {
                    bool ok = is_def ? (!c.bookId.has_value() || c.bookId->empty())
                                     : (c.bookId.has_value() && *c.bookId == selected->id);
                    if (!ok) continue;
                    if (!first) w.ch(',');
                    first = false;
                    c.write(w);
                }
            }
            w.ch(']');
            w.key("accounts", true); write_accounts_array(w);
            w.key("tags", true); write_tags_array(w);
            w.key("records", true);
            w.ch('[');
            size_t lim = std::min<size_t>(matches.size(), 2);
            for (size_t i = 0; i < lim; ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(matches[i]), false);
            }
            w.ch(']');
            w.key("matchCount", true); w.uint_val(matches.size());
            w.ch('}');
            return;
        }

        if (action == "recordLookup") {
            auto hit = find_by_pkey(rec_tbl, req.get("recordId")->str);
            w.ch('{');
            w.key("item");
            if (hit) rc.write_record(w, *hit, true); else w.null_val();
            w.ch('}');
            return;
        }

        if (action == "accountLookup") {
            const std::string& aid = req.get("accountId")->str;
            auto at = tbl("ICAssetModel");
            auto hit = find_by_pkey(at, aid);
            w.ch('{');
            w.key("item");
            if (!hit) {
                w.null_val();
                w.key("touchRecord", true); w.null_val();
                w.ch('}');
                return;
            }
            read_account(*hit, at).write(w);
            w.key("touchRecord", true); write_touch_record(w, aid);
            w.ch('}');
            return;
        }

        if (action == "accountAnchors") {
            const std::string& aid = req.get("accountId")->str;
            size_t limit = req.has("limit") ? static_cast<size_t>(req.get("limit")->inum) : 5;
            w.ch('{');
            w.key("items"); write_anchors_array(w, aid, limit);
            w.ch('}');
            return;
        }

        if (action == "currencyRates") {
            write_currency_rates(w, true);
            return;
        }

        if (action == "writeContext") {
            execute_write_context(req, w);
            return;
        }

        fail_query("INVALID_QUERY", "Unsupported reader action");
    }

    void execute_write_context(const JsonVal& req, JsonWriter& w)
    {
        const auto& books = all_books();
        const auto& cats = all_categories();
        const auto& accts = all_accounts();
        const auto& tags = all_tags();
        auto savings = read_all_savings();

        // Resolve single-shot selectors identically to src/realm-reader.cjs
        std::optional<std::string> eff_account_id;
        if (const JsonVal* v = req.get("accountId")) eff_account_id = v->str;
        else if (const JsonVal* sel = req.get("accountSelector")) {
            const JsonVal* kind_v = req.get("accountKind");
            std::vector<const AccountItem*> by_id, by_title;
            for (const auto& a : accts) {
                if (kind_v) {
                    int64_t dep = (kind_v->str == "borrow") ? 0 : 1;
                    if (!(a.accountType == 2 && a.depositType == dep && a.status != 2)) continue;
                }
                if (a.id == sel->str) by_id.push_back(&a);
                if (a.title.has_value() && *a.title == sel->str) by_title.push_back(&a);
            }
            if (by_id.size() == 1) eff_account_id = by_id[0]->id;
            else if (by_id.empty() && by_title.size() == 1) eff_account_id = by_title[0]->id;
        }

        std::optional<std::string> eff_tag_id;
        if (const JsonVal* v = req.get("tagId")) eff_tag_id = v->str;
        else if (const JsonVal* sel = req.get("tagSelector")) {
            std::vector<const TagItem*> by_id, by_title;
            for (const auto& t : tags) {
                if (t.id == sel->str) by_id.push_back(&t);
                if (t.title.has_value() && *t.title == sel->str) by_title.push_back(&t);
            }
            if (by_id.size() == 1) eff_tag_id = by_id[0]->id;
            else if (by_id.empty() && by_title.size() == 1) eff_tag_id = by_title[0]->id;
        }

        std::optional<std::string> eff_saving_id;
        if (const JsonVal* v = req.get("savingId")) eff_saving_id = v->str;
        else if (const JsonVal* sel = req.get("savingSelector")) {
            std::vector<const SavingItem*> by_id, by_name;
            for (const auto& s : savings) {
                if (s.status == 2) continue;
                if (s.id == sel->str) by_id.push_back(&s);
                if (s.planName.has_value() && *s.planName == sel->str) by_name.push_back(&s);
            }
            if (by_id.size() == 1) eff_saving_id = by_id[0]->id;
            else if (by_id.empty() && by_name.size() == 1) eff_saving_id = by_name[0]->id;
        }

        // Single record lookup
        std::optional<realm::Obj> record_obj;
        if (const JsonVal* rid = req.get("recordId")) {
            record_obj = find_by_pkey(rec_tbl, rid->str);
        }

        w.ch('{');
        w.key("books"); write_books_array(w);
        w.key("categories", true); write_categories_array(w);
        w.key("accounts", true); write_accounts_array(w);

        // record
        w.key("record", true);
        if (record_obj) rc.write_record(w, *record_obj, true); else w.null_val();

        // claimGroup
        std::optional<std::string> claim_lookup;
        if (record_obj) {
            auto cid = col_str(*record_obj, rc.claimId);
            if (cid && !cid->empty()) claim_lookup = cid;
        }
        if (!claim_lookup && req.has("claimId")) claim_lookup = req.get("claimId")->str;
        w.key("claimGroup", true);
        w.ch('[');
        if (claim_lookup) {
            struct CRow { int64_t cst; double ts; std::string pk; realm::ObjKey ok; };
            std::vector<CRow> cg;
            for (const auto& r : *rec_tbl) {
                auto cid = col_str(r, rc.claimId);
                if (cid && *cid == *claim_lookup) {
                    cg.push_back({col_int(r, rc.claimStatusType), col_dbl(r, rc.timestamp),
                                  col_str(r, rc.pKey).value_or(""), r.get_key()});
                }
            }
            std::sort(cg.begin(), cg.end(), [](const CRow& a, const CRow& b) {
                if (a.cst != b.cst) return a.cst < b.cst;
                if (a.ts != b.ts) return a.ts < b.ts;
                return a.pk < b.pk;
            });
            for (size_t i = 0; i < cg.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(cg[i].ok), true);
            }
        }
        w.ch(']');

        // refundGroup
        std::optional<std::string> refund_lookup;
        if (req.has("refundKey")) refund_lookup = req.get("refundKey")->str;
        else if (record_obj) {
            auto rk = col_str(*record_obj, rc.refundRelatedPkey);
            if (rk && !rk->empty()) refund_lookup = rk;
        }
        if (!refund_lookup && req.has("refundFallbackKey")) refund_lookup = req.get("refundFallbackKey")->str;
        w.key("refundGroup", true);
        w.ch('[');
        if (refund_lookup && !refund_lookup->empty()) {
            std::unordered_set<std::string> wanted;
            for (const auto& tok : split_char(*refund_lookup, ',', true)) {
                auto t = trim_ascii(tok);
                if (!t.empty()) wanted.insert(t);
            }
            if (!wanted.empty()) {
                struct RRow { double ts; std::string pk; realm::ObjKey ok; };
                std::vector<RRow> rg;
                for (const auto& r : *rec_tbl) {
                    auto rk = col_str(r, rc.refundRelatedPkey);
                    if (!rk || rk->empty()) continue;
                    bool hit = false;
                    for (const auto& tok : split_char(*rk, ',', true)) {
                        if (wanted.count(trim_ascii(tok))) { hit = true; break; }
                    }
                    if (hit) rg.push_back({col_dbl(r, rc.timestamp), col_str(r, rc.pKey).value_or(""), r.get_key()});
                }
                std::sort(rg.begin(), rg.end(), [](const RRow& a, const RRow& b) {
                    if (a.ts != b.ts) return a.ts < b.ts;
                    return a.pk < b.pk;
                });
                for (size_t i = 0; i < rg.size(); ++i) {
                    if (i) w.ch(',');
                    rc.write_record(w, rec_tbl->get_object(rg[i].ok), true);
                }
            }
        }
        w.ch(']');

        // feePair
        std::optional<std::string> fee_lookup;
        if (req.has("feeKey")) fee_lookup = req.get("feeKey")->str;
        else if (record_obj) fee_lookup = col_str(*record_obj, rc.pKey);
        w.key("feePair", true);
        w.ch('[');
        if (fee_lookup && !fee_lookup->empty()) {
            std::unordered_set<std::string> seen;
            std::vector<realm::ObjKey> pair;
            auto add_fee = [&](const realm::Obj& o) {
                std::string pk = col_str(o, rc.pKey).value_or("");
                if (seen.insert(pk).second) pair.push_back(o.get_key());
            };
            if (auto center = find_by_pkey(rec_tbl, *fee_lookup)) {
                add_fee(*center);
                auto frp = col_str(*center, rc.feeRelatedPkey);
                if (frp && !frp->empty()) {
                    if (auto partner = find_by_pkey(rec_tbl, *frp)) add_fee(*partner);
                }
            }
            for (const auto& r : *rec_tbl) {
                auto frp = col_str(r, rc.feeRelatedPkey);
                if (frp && *frp == *fee_lookup) add_fee(r);
            }
            for (size_t i = 0; i < pair.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(pair[i]), true);
            }
        }
        w.ch(']');

        // combinationGroup
        w.key("combinationGroup", true);
        w.ch('[');
        if (const JsonVal* cid = req.get("combinationId")) {
            std::unordered_set<std::string> seen;
            struct CombRow { int64_t flag; std::string pk; realm::ObjKey ok; };
            std::vector<CombRow> cg;
            auto add_c = [&](const realm::Obj& o) {
                std::string pk = col_str(o, rc.pKey).value_or("");
                if (seen.insert(pk).second) {
                    cg.push_back({col_int(o, rc.combinationFlag), pk, o.get_key()});
                }
            };
            if (auto center = find_by_pkey(rec_tbl, cid->str)) {
                add_c(*center);
                std::optional<realm::Obj> main_row = center;
                if (col_int(*center, rc.combinationFlag) == 0) {
                    auto rel = col_str(*center, rc.combinationRelatedPkey);
                    if (rel && !rel->empty()) {
                        if (auto prow = find_by_pkey(rec_tbl, *rel)) {
                            main_row = prow;
                            add_c(*prow);
                        }
                    }
                }
                if (main_row && col_int(*main_row, rc.combinationFlag) == 1) {
                    auto rel = col_str(*main_row, rc.combinationRelatedPkey);
                    if (rel && !rel->empty()) {
                        for (const auto& tok : split_char(*rel, ',', true)) {
                            auto t = trim_ascii(tok);
                            if (t.empty()) continue;
                            if (auto cr = find_by_pkey(rec_tbl, t)) add_c(*cr);
                        }
                    }
                    std::string main_pk = col_str(*main_row, rc.pKey).value_or("");
                    for (const auto& r : *rec_tbl) {
                        auto rrel = col_str(r, rc.combinationRelatedPkey);
                        if (rrel && *rrel == main_pk) add_c(r);
                    }
                }
            }
            std::sort(cg.begin(), cg.end(), [](const CombRow& a, const CombRow& b) {
                if (a.flag != b.flag) return a.flag > b.flag;
                return a.pk < b.pk;
            });
            for (size_t i = 0; i < cg.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(cg[i].ok), true);
            }
        }
        w.ch(']');

        // batchRecords
        w.key("batchRecords", true);
        w.ch('[');
        if (const JsonVal* bid_v = req.get("batchId")) {
            const std::string& bid = bid_v->str;
            std::string import_prefix = "icost-cli:import_" + bid + "_r";
            std::string direct_prefix = "icost-cli:" + bid;
            std::unordered_set<std::string> req_set;
            if (const JsonVal* br = req.get("batchRequestIds")) {
                for (const auto& el : br->arr) req_set.insert(el.str);
            }
            struct BRow { double ts; std::string pk; realm::ObjKey ok; };
            std::vector<BRow> brs;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto rm_opt = col_str(r, rc.remark);
                if (!rm_opt || rm_opt->rfind("icost-cli:", 0) != 0) continue;
                const std::string& rm = *rm_opt;
                bool matched = false;
                if (rm.rfind(import_prefix, 0) == 0) {
                    size_t p = import_prefix.size();
                    size_t start_d = p;
                    while (p < rm.size() && rm[p] >= '0' && rm[p] <= '9') ++p;
                    if (p > start_d && (p == rm.size() || rm[p] == '\n')) matched = true;
                }
                if (!matched && rm.rfind(direct_prefix, 0) == 0) {
                    size_t p = direct_prefix.size();
                    if (p == rm.size() || rm[p] == '\n') matched = true;
                }
                if (!matched && !req_set.empty()) {
                    size_t nl = rm.find('\n');
                    std::string tok = (nl == std::string::npos) ? rm.substr(10) : rm.substr(10, nl - 10);
                    if (req_set.count(tok)) matched = true;
                }
                if (matched) brs.push_back({col_dbl(r, rc.timestamp), col_str(r, rc.pKey).value_or(""), r.get_key()});
            }
            std::sort(brs.begin(), brs.end(), [](const BRow& a, const BRow& b) {
                if (a.ts != b.ts) return a.ts < b.ts;
                return a.pk < b.pk;
            });
            for (size_t i = 0; i < brs.size(); ++i) {
                if (i) w.ch(',');
                rc.write_record(w, rec_tbl->get_object(brs[i].ok), true);
            }
        }
        w.ch(']');

        // budgets & budget
        bool want_budgets = (req.get("includeBudgets") && req.get("includeBudgets")->b) || req.has("budgetId");
        const JsonVal* budget_id_v = req.get("budgetId");
        std::optional<realm::ObjKey> found_budget_ok;
        auto bt = tbl("ICBudgetModel");
        w.key("budgets", true);
        w.ch('[');
        if (want_budgets && bt) {
            auto c_pk = bt->get_column_key("pKey");
            bool first = true;
            for (const auto& r : *bt) {
                if (!first) w.ch(',');
                first = false;
                write_budget_obj(w, r, bt);
                if (budget_id_v && !found_budget_ok && col_str(r, c_pk).value_or("") == budget_id_v->str) {
                    found_budget_ok = r.get_key();
                }
            }
        }
        w.ch(']');
        w.key("budget", true);
        if (found_budget_ok && bt) write_budget_obj(w, bt->get_object(*found_budget_ok), bt);
        else w.null_val();

        // book
        w.key("book", true);
        if (const JsonVal* bkid = req.get("bookId")) {
            const BookItem* found = nullptr;
            for (const auto& b : books) { if (b.id == bkid->str) { found = &b; break; } }
            if (found) found->write(w); else w.null_val();
        }
        else {
            w.null_val();
        }

        // regularPlans & regularPlan
        bool want_reg = (req.get("includeRegularPlans") && req.get("includeRegularPlans")->b) || req.has("regularId");
        const JsonVal* reg_id_v = req.get("regularId");
        std::optional<realm::ObjKey> found_reg_ok;
        auto pt = tbl("PSRegularAccountingModel");
        w.key("regularPlans", true);
        w.ch('[');
        if (want_reg && pt) {
            auto c_pk = pt->get_column_key("pKey");
            bool first = true;
            for (const auto& r : *pt) {
                if (!first) w.ch(',');
                first = false;
                write_regular_plan_obj(w, r, pt);
                if (reg_id_v && !found_reg_ok && col_str(r, c_pk).value_or("") == reg_id_v->str) {
                    found_reg_ok = r.get_key();
                }
            }
        }
        w.ch(']');
        w.key("regularPlan", true);
        if (found_reg_ok && pt) write_regular_plan_obj(w, pt->get_object(*found_reg_ok), pt);
        else w.null_val();

        // installmentRecords
        bool want_inst = (req.get("includeInstallmentRecords") && req.get("includeInstallmentRecords")->b) ||
                         req.has("installmentId");
        w.key("installmentRecords", true);
        w.ch('[');
        if (want_inst) {
            const JsonVal* iid = req.get("installmentId");
            bool first = true;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto ipk = col_str(r, rc.installmentPKey);
                bool ok = false;
                if (iid) {
                    ok = ipk.has_value() && *ipk == iid->str;
                }
                else {
                    int64_t tp = col_int(r, rc.type);
                    int64_t tt = col_int(r, rc.transferType);
                    ok = (ipk.has_value() && !ipk->empty()) || (tp == 3 && (tt == 4 || tt == 5 || tt == 6));
                }
                if (!ok) continue;
                if (!first) w.ch(',');
                first = false;
                rc.write_record(w, r, true);
            }
        }
        w.ch(']');

        // templates & template
        bool want_tpl = (req.get("includeTemplates") && req.get("includeTemplates")->b) || req.has("templateId");
        const JsonVal* tpl_id_v = req.get("templateId");
        std::optional<realm::ObjKey> found_tpl_ok;
        auto tt_tbl = tbl("ICTempleteModel");
        w.key("templates", true);
        w.ch('[');
        if (want_tpl && tt_tbl) {
            auto c_pk = tt_tbl->get_column_key("pKey");
            bool first = true;
            for (const auto& r : *tt_tbl) {
                if (!first) w.ch(',');
                first = false;
                write_template_obj(w, r, tt_tbl);
                if (tpl_id_v && !found_tpl_ok && col_str(r, c_pk).value_or("") == tpl_id_v->str) {
                    found_tpl_ok = r.get_key();
                }
            }
        }
        w.ch(']');
        w.key("template", true);
        if (found_tpl_ok && tt_tbl) write_template_obj(w, tt_tbl->get_object(*found_tpl_ok), tt_tbl);
        else w.null_val();

        // existingRecordPkeys & existingRefundKeys
        bool want_pkeys = req.get("includeRecordPkeys") && req.get("includeRecordPkeys")->b;
        if (want_pkeys) {
            std::vector<std::string> pks;
            std::vector<std::string> rks_vec;
            std::unordered_set<std::string> rks_seen;
            pks.reserve(rec_tbl->size());
            for (const auto& r : *rec_tbl) {
                if (auto pk = col_str(r, rc.pKey); pk && !pk->empty()) pks.push_back(*pk);
                if (auto rk = col_str(r, rc.refundRelatedPkey); rk && !rk->empty()) {
                    for (const auto& tok : split_char(*rk, ',', true)) {
                        auto t = trim_ascii(tok);
                        if (!t.empty() && rks_seen.insert(t).second) rks_vec.push_back(t);
                    }
                }
            }
            w.key("existingRecordPkeys", true);
            w.ch('[');
            for (size_t i = 0; i < pks.size(); ++i) { if (i) w.ch(','); w.str(pks[i]); }
            w.ch(']');
            w.key("existingRefundKeys", true);
            w.ch('[');
            for (size_t i = 0; i < rks_vec.size(); ++i) { if (i) w.ch(','); w.str(rks_vec[i]); }
            w.ch(']');
        }
        else {
            w.key("existingRecordPkeys", true); w.null_val();
            w.key("existingRefundKeys", true); w.null_val();
        }

        // account, touchRecord, anchors, latestAnchorsByAccount, accountRefs, accountTemplateRefs, currencyRates, future counts
        auto at = tbl("ICAssetModel");
        std::optional<realm::Obj> acct_obj = eff_account_id ? find_by_pkey(at, *eff_account_id) : std::nullopt;
        w.key("account", true);
        if (acct_obj) read_account(*acct_obj, at).write(w); else w.null_val();

        w.key("touchRecord", true);
        if (acct_obj) write_touch_record(w, *eff_account_id); else w.null_val();

        w.key("anchors", true);
        if (acct_obj) write_anchors_array(w, *eff_account_id, 5); else w.raw("[]");

        // latestAnchorsByAccount
        struct LatestAnchor { std::string id; double ts; std::optional<std::string> amount; };
        std::map<std::string, LatestAnchor> latest_anchors;
        for (const auto& r : *rec_tbl) {
            int64_t st = col_int(r, rc.status);
            if ((st != 0 && st != 1) || col_int(r, rc.type) != 2) continue;
            auto aid = col_str(r, rc.accountID);
            if (!aid || aid->empty()) continue;
            double ts = col_dbl(r, rc.timestamp, 0.0);
            std::string pk = col_str(r, rc.pKey).value_or("");
            auto it = latest_anchors.find(*aid);
            if (it == latest_anchors.end() || ts > it->second.ts || (ts == it->second.ts && pk > it->second.id)) {
                latest_anchors[*aid] = {pk, ts, col_str(r, rc.price)};
            }
        }
        w.key("latestAnchorsByAccount", true);
        w.ch('{');
        bool first_la = true;
        for (const auto& [aid, la] : latest_anchors) {
            w.key_str(aid, !first_la);
            first_la = false;
            w.ch('{');
            w.key("id"); w.str(la.id);
            w.key("timestamp", true); w.double_val(la.ts);
            w.key("amount", true); w.opt_str(la.amount);
            w.ch('}');
        }
        w.ch('}');

        // accountRefs, accountTemplateRefs, futureRecordCount, futureAnchorCount
        w.key("accountRefs", true);
        w.ch('[');
        int64_t fut_rec = -1, fut_anch = -1;
        const JsonVal* now_v = req.get("nowEpochMs");
        if (acct_obj) {
            const std::string& aid = *eff_account_id;
            if (now_v && now_v->kind == JsonVal::NUM) { fut_rec = 0; fut_anch = 0; }
            bool first_ar = true;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto a = col_str(r, rc.accountID);
                auto f = col_str(r, rc.fromAccountID);
                auto t = col_str(r, rc.toAccountID);
                auto fa = col_str(r, rc.feeInAssetPkey);
                auto da = col_str(r, rc.discountInAssetPkey);
                bool core_hit = (a && *a == aid) || (f && *f == aid) || (t && *t == aid);
                bool any_hit = core_hit || (fa && *fa == aid) || (da && *da == aid);
                if (any_hit) {
                    if (!first_ar) w.ch(',');
                    first_ar = false;
                    rc.write_record(w, r, true);
                }
                if (core_hit && fut_rec >= 0 && col_dbl(r, rc.timestamp) > now_v->num) {
                    if (col_int(r, rc.type) == 2) ++fut_anch; else ++fut_rec;
                }
            }
        }
        w.ch(']');

        w.key("accountTemplateRefs", true);
        w.ch('[');
        if (acct_obj && pt) {
            const std::string& aid = *eff_account_id;
            auto c = [&](const char* n) { return pt->get_column_key(n); };
            bool first_at = true;
            for (const auto& r : *pt) {
                int64_t st = col_int(r, c("status"));
                if (st == 2) continue;
                auto match = [&](const char* cn) {
                    auto v = col_str(r, c(cn));
                    return v && *v == aid;
                };
                if (match("accountID") || match("toAccountID") || match("feeAccountID") ||
                    match("discountAccountID") || match("installmentAccountId")) {
                    if (!first_at) w.ch(',');
                    first_at = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("name", true); w.opt_str(col_str(r, c("name")));
                    w.key("status", true); w.int_val(st);
                    w.ch('}');
                }
            }
        }
        w.ch(']');

        w.key("currencyRates", true); write_currency_rates(w, false);

        w.key("futureRecordCount", true);
        if (fut_rec >= 0) w.int_val(fut_rec); else w.null_val();
        w.key("futureAnchorCount", true);
        if (fut_anch >= 0) w.int_val(fut_anch); else w.null_val();

        // savings, saving, savingRefs
        w.key("savings", true);
        w.ch('[');
        for (size_t i = 0; i < savings.size(); ++i) {
            if (i) w.ch(',');
            savings[i].write(w);
        }
        w.ch(']');

        const SavingItem* found_saving = nullptr;
        if (eff_saving_id) {
            for (const auto& s : savings) { if (s.id == *eff_saving_id) { found_saving = &s; break; } }
        }
        w.key("saving", true);
        if (found_saving) found_saving->write(w); else w.null_val();

        w.key("savingRefs", true);
        w.ch('{');
        if (found_saving) {
            std::vector<std::string> rids;
            std::unordered_set<std::string> rseen;
            collect_json_obj_string_values(found_saving->relatedJson, rids, rseen);
            bool first_sr = true;
            for (const auto& rid : rids) {
                if (auto obj = find_by_pkey(rec_tbl, rid)) {
                    w.key_str(rid, !first_sr);
                    first_sr = false;
                    rc.write_record(w, *obj, true);
                }
            }
        }
        w.ch('}');

        // tags, tagGroups, tag, tagRefs, tagGroup
        w.key("tags", true); write_tags_array(w);
        w.key("tagGroups", true); write_tag_groups_array(w);

        w.key("tag", true);
        if (eff_tag_id) {
            const TagItem* ft = nullptr;
            for (const auto& t : tags) { if (t.id == *eff_tag_id) { ft = &t; break; } }
            if (ft) ft->write(w); else w.null_val();
        }
        else {
            w.null_val();
        }

        w.key("tagRefs", true);
        w.ch('[');
        if (eff_tag_id) {
            bool first_tr = true;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto tk = col_str(r, rc.tagKeys);
                if (!tk || tk->empty()) continue;
                auto parts = split_char(*tk, '#', true);
                if (std::find(parts.begin(), parts.end(), *eff_tag_id) != parts.end()) {
                    if (!first_tr) w.ch(',');
                    first_tr = false;
                    rc.write_record(w, r, true);
                }
            }
        }
        w.ch(']');

        w.key("tagGroup", true);
        if (const JsonVal* tgid = req.get("tagGroupId")) {
            const TagGroupItem* fg = nullptr;
            for (const auto& gr : all_tag_groups()) { if (gr.id == tgid->str) { fg = &gr; break; } }
            if (fg) fg->write(w); else w.null_val();
        }
        else {
            w.null_val();
        }

        // category, categoryRefs, templateRefs, budgetRefs
        const JsonVal* cat_id_v = req.get("categoryId");
        w.key("category", true);
        if (cat_id_v) {
            const CategoryItem* fc = nullptr;
            for (const auto& c : cats) { if (c.id == cat_id_v->str) { fc = &c; break; } }
            if (fc) fc->write(w); else w.null_val();
        }
        else {
            w.null_val();
        }

        w.key("categoryRefs", true);
        w.ch('[');
        if (cat_id_v) {
            bool first_cr = true;
            for (const auto& r : *rec_tbl) {
                int64_t st = col_int(r, rc.status);
                if (st != 0 && st != 1) continue;
                auto tp = col_str(r, rc.typePkey);
                if (tp && *tp == cat_id_v->str) {
                    if (!first_cr) w.ch(',');
                    first_cr = false;
                    rc.write_record(w, r, true);
                }
            }
        }
        w.ch(']');

        w.key("templateRefs", true);
        w.ch('[');
        if (cat_id_v && pt) {
            auto c = [&](const char* n) { return pt->get_column_key(n); };
            bool first_tp = true;
            for (const auto& r : *pt) {
                auto tp = col_str(r, c("typePkey"));
                if (tp && *tp == cat_id_v->str) {
                    if (!first_tp) w.ch(',');
                    first_tp = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("name", true); w.opt_str(col_str(r, c("name")));
                    w.key("typePkey", true); w.opt_str(tp);
                    w.key("typeIconTitle", true); w.opt_str(col_str(r, c("typeIconTitle")));
                    w.key("typeIconName", true); w.opt_str(col_str(r, c("typeIconName")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.ch('}');
                }
            }
        }
        w.ch(']');

        w.key("budgetRefs", true);
        w.ch('[');
        if (cat_id_v && bt) {
            auto c = [&](const char* n) { return bt->get_column_key(n); };
            bool first_br = true;
            for (const auto& r : *bt) {
                bool hit = false;
                if (auto cb = col_str(r, c("categoryBudgets")); cb && !cb->empty()) {
                    try {
                        JsonVal p = parse_json(*cb);
                        if (p.kind == JsonVal::OBJ && p.has(cat_id_v->str)) hit = true;
                    }
                    catch (...) {}
                }
                if (!hit) {
                    if (auto nc = col_str(r, c("noCountCategory")); nc && !nc->empty()) {
                        try {
                            JsonVal p = parse_json(*nc);
                            if (p.kind == JsonVal::ARR) {
                                for (const auto& el : p.arr) {
                                    if (el.kind == JsonVal::STR && el.str == cat_id_v->str) { hit = true; break; }
                                }
                            }
                        }
                        catch (...) {}
                    }
                }
                if (hit) {
                    if (!first_br) w.ch(',');
                    first_br = false;
                    w.ch('{');
                    w.key("id"); w.opt_str(col_str(r, c("pKey")));
                    w.key("status", true); w.int_val(col_int(r, c("status")));
                    w.key("budgetType", true); w.int_val(col_int(r, c("budgetType")));
                    w.key("year", true); w.int_val(col_int(r, c("year")));
                    w.key("month", true); w.int_val(col_int(r, c("month")));
                    w.ch('}');
                }
            }
        }
        w.ch(']');

        // recordMap
        w.key("recordMap", true);
        w.ch('{');
        if (const JsonVal* rids = req.get("recordIds")) {
            std::unordered_set<std::string> emitted;
            bool first_rm = true;
            for (const auto& el : rids->arr) {
                if (!emitted.insert(el.str).second) continue;
                w.key_str(el.str, !first_rm);
                first_rm = false;
                if (auto obj = find_by_pkey(rec_tbl, el.str)) rc.write_record(w, *obj, true);
                else w.null_val();
            }
        }
        w.ch('}');

        // assetGroups
        w.key("assetGroups", true);
        w.ch('[');
        if (auto agt = tbl("ICAssetGroupModel")) {
            bool first = true;
            for (const auto& r : *agt) {
                if (!first) w.ch(',');
                first = false;
                write_asset_group_obj(w, r, agt);
            }
        }
        w.ch(']');

        // sortRows (modelType == 0)
        w.key("sortRows", true);
        w.ch('[');
        if (auto srt = tbl("ICAssetSortModel")) {
            auto c_mt = srt->get_column_key("modelType");
            bool first = true;
            for (const auto& r : *srt) {
                if (col_int(r, c_mt) != 0) continue;
                if (!first) w.ch(',');
                first = false;
                write_sort_row_obj(w, r, srt);
            }
        }
        w.ch(']');

        w.ch('}');
    }
};

inline int run_query_command(const std::string& snapshot_path)
{
    try {
        std::string real_file = validate_snapshot_path(snapshot_path);
        std::string stdin_buf((std::istreambuf_iterator<char>(std::cin)), std::istreambuf_iterator<char>());
        JsonVal request = parse_json(stdin_buf);
        validate_request(request);

        HeaderInfo h = read_header(real_file);
        if (h.slot[0] != kExpectedFormat || h.slot[1] != kExpectedFormat || h.current != kExpectedFormat ||
            std::memcmp(h.mnemonic, "T-DB", 4) != 0) {
            fail_query("READER_FAILED", "unsupported Realm file format (expected format 23)");
        }

        realm::Group grp(real_file);
        uint64_t schema_ver = realm::ObjectStore::get_schema_version(grp);
        realm::Schema schema = realm::ObjectStore::schema_from_group(grp);
        validate_schema_group(schema_ver, schema);

        QueryCtx ctx(grp, schema);
        JsonWriter w(16384);
        w.ch('{');
        w.key("schemaVersion"); w.uint_val(schema_ver);
        w.key("data", true);
        ctx.execute(request, w);
        w.raw("}\n");
        std::fwrite(w.out.data(), 1, w.out.size(), stdout);
        return 0;
    }
    catch (const QueryError& e) {
        std::string msg = e.msg.size() > 1000 ? e.msg.substr(0, 1000) : e.msg;
        std::cerr << "{\"code\":\"" << json_escape(e.code) << "\",\"message\":\"" << json_escape(msg) << "\"}\n";
        return 1;
    }
    catch (const std::exception& e) {
        std::string msg = e.what();
        if (msg.size() > 1000) msg.resize(1000);
        std::cerr << "{\"code\":\"READER_FAILED\",\"message\":\"" << json_escape(msg) << "\"}\n";
        return 1;
    }
}

} // namespace reader_impl
