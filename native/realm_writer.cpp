// icost-realm-writer — Realm Core 13.22.0 Object Store C API writer for iCost 4.7.x / 4.8.x.
//
// Built from the official realm-core v13.22.0 source (Sync=OFF, arm64) with
// format-upgrade disabled, format 23 / schema {25101000101, 26081900101}
// asserted before and after every transaction.  It is the only component that
// opens the iCost Realm for writing; Python (icost_realm.py) owns all policy
// decisions.
//
// Commands:
//   info    <realm_path>
//   dump    <realm_path> <out_json>
//   update  --realm <p> (--allow-live|--allow-copy) --expected-sha256 <hex>
//           --class ICRecordModel|ICAssetModel --pKey <pk>
//           [--expect-string FIELD VALUE | --expect-null FIELD |
//            --expect-int FIELD N | --expect-double FIELD D | --expect-bool FIELD 0|1]
//           [--set-string FIELD VALUE | --set-null FIELD |
//            --set-int FIELD N | --set-double FIELD D | --set-bool FIELD 0|1]
//           [--touch-pKey <pk> --touch-field price]
//   create-balance-anchor
//           --realm <p> (--allow-live|--allow-copy) --expected-sha256 <hex>
//           --pKey <new_record_pk> --account-pKey <pk>
//           --account-expect-price <rawPrice>
//           --set-string FIELD VALUE | --set-null FIELD | --set-int FIELD N |
//           --set-double FIELD D | --set-bool FIELD 0|1   (complete type=2 template)
//   create-asset  (development builds only: compile with -DICost_WRITER_ENABLE_CREATE_ASSET;
//                  excluded from the production binary, not exposed by the CLI)
//           --realm <p> (--allow-live|--allow-copy) --expected-sha256 <hex>
//           --pKey <new_account_pk>
//           --set-* FIELD VALUE ...                      (complete ICAssetModel template)
//           --sort-pKey <pk> --sort-expect-account-ids <old> --sort-account-ids <new>
//           --sort-book-json <newJson> --sort-modify-tp <d> --sort-timestamp <d>  (repeatable group)
//
// Safety invariants enforced here (in addition to Python policy):
//   * read-only commands never create/upgrade files;
//   * write commands require the expected SHA-256 of the whole Realm file;
//   * only the exact live container Realm path with --allow-live, or another
//     regular file with --allow-copy (rehearsal / tests), is accepted;
//   * ICRecordModel updates are limited to plain type 0/1 records, a soft
//     delete must be status=2 + syncStatus=0 + modifyTp, and type never changes;
//   * ICAssetModel updates may only change accountName/modifyTp/syncStatus;
//   * create-balance-anchor creates a type=2, assetUpdateType=0, status=1,
//     syncStatus=0 anchor with null book/category and updates the derived
//     account price in the same transaction.

#include <realm.h>
#include <realm/group.hpp>
#include <realm/mixed.hpp>
#include <realm/table.hpp>
#include <realm/object-store/object_schema.hpp>
#include <realm/object-store/object_store.hpp>
#include <realm/object-store/property.hpp>
#include <realm/object-store/schema.hpp>
#include <realm/object-store/shared_realm.hpp>

#include <CommonCrypto/CommonDigest.h>

#include <algorithm>
#include <cerrno>
#include <charconv>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <map>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {

constexpr int kExpectedFormat = 23;
// iCost 4.7.x (25101000101) and iCost 4.8.x (26081900101) share format 23 and
// all 25 business tables; 4.8.x only adds optional ICAssetSortModel.regularAccountingIDs.
constexpr uint64_t kSupportedSchema47 = 25101000101ULL;
constexpr uint64_t kSupportedSchema48 = 26081900101ULL;

bool is_supported_schema(uint64_t schema)
{
    return schema == kSupportedSchema47 || schema == kSupportedSchema48;
}

[[noreturn]] void die(const std::string& code, const std::string& msg)
{
    auto esc = [](const std::string& s) {
        std::string out;
        for (unsigned char c : s) {
            switch (c) {
                case '"': out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                default:
                    if (c < 0x20) {
                        char buf[8];
                        std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                        out += buf;
                    }
                    else {
                        out.push_back(static_cast<char>(c));
                    }
            }
        }
        return out;
    };
    std::cout << "{\"ok\":false,\"code\":\"" << esc(code) << "\",\"error\":\"" << esc(msg) << "\"}\n";
    std::exit(2);
}

std::string json_escape(const std::string& s)
{
    std::string out;
    out.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                }
                else {
                    out.push_back(static_cast<char>(c));
                }
        }
    }
    return out;
}

std::string live_realm_path()
{
    const char* home = std::getenv("HOME");
    if (!home || !*home) return "";
    return std::string(home) +
           "/Library/Containers/com.gostraight.smallAccountBook/Data/Library/Application Support/default.realm";
}

std::string sha256_hex_file(const std::string& path)
{
    int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) die("IO_ERROR", "cannot open for hashing: " + std::string(std::strerror(errno)));
    CC_SHA256_CTX ctx;
    CC_SHA256_Init(&ctx);
    char buf[1 << 16];
    ssize_t n;
    while ((n = ::read(fd, buf, sizeof(buf))) > 0) {
        CC_SHA256_Update(&ctx, buf, static_cast<CC_LONG>(n));
    }
    int err = errno;
    ::close(fd);
    if (n < 0) die("IO_ERROR", "read failed while hashing: " + std::string(std::strerror(err)));
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &ctx);
    std::ostringstream out;
    for (unsigned char b : digest) out << std::hex << std::setw(2) << std::setfill('0') << static_cast<int>(b);
    return out.str();
}

struct HeaderInfo {
    uint8_t mnemonic[4];
    int slot[2];
    int flags;
    int selector;
    int current;
};

HeaderInfo read_header(const std::string& path)
{
    int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) die("IO_ERROR", "open header failed: " + std::string(std::strerror(errno)));
    uint8_t buf[24] = {};
    ssize_t n = ::read(fd, buf, sizeof(buf));
    ::close(fd);
    if (n != 24) die("FORMAT_UNSUPPORTED", "short header read");
    HeaderInfo h {};
    std::memcpy(h.mnemonic, buf + 16, 4);
    h.slot[0] = buf[20];
    h.slot[1] = buf[21];
    h.flags = buf[23];
    h.selector = (h.flags & 1) ? 1 : 0;
    h.current = h.slot[h.selector];
    return h;
}

void require_format23(const HeaderInfo& h)
{
    if (h.slot[0] != kExpectedFormat || h.slot[1] != kExpectedFormat) {
        die("FORMAT_UNSUPPORTED", "file header format slots are not [23,23]");
    }
    if (h.current != kExpectedFormat) die("FORMAT_UNSUPPORTED", "current file format is not 23");
    if (std::memcmp(h.mnemonic, "T-DB", 4) != 0) die("FORMAT_UNSUPPORTED", "unexpected header mnemonic");
}

std::string realm_error_text()
{
    realm_error_t err {};
    if (realm_get_last_error(&err) && err.message) return std::string(err.message);
    return "unknown realm error";
}

void check_regular_file(const std::string& path, bool allow_live, bool allow_copy)
{
    struct stat st {};
    if (::lstat(path.c_str(), &st) != 0) {
        die("REALM_UNAVAILABLE", "lstat failed: " + std::string(std::strerror(errno)) + " path=" + path);
    }
    if (!S_ISREG(st.st_mode)) die("UNSAFE_PATH", "not a regular file (symlink/dir/other rejected)");
    if (st.st_nlink != 1) die("UNSAFE_PATH", "nlink != 1");
    if (st.st_uid != ::getuid()) die("UNSAFE_PATH", "owner is not current user");

    char realbuf[PATH_MAX];
    if (!::realpath(path.c_str(), realbuf)) die("UNSAFE_PATH", "realpath failed");
    std::string real(realbuf);
    std::string parent = real.substr(0, real.find_last_of('/'));
    char parentbuf[PATH_MAX];
    if (!::realpath(parent.c_str(), parentbuf)) die("UNSAFE_PATH", "parent realpath failed");
    std::string real_parent(parentbuf);

    std::string live = live_realm_path();
    std::string live_real = live;
    char livebuf[PATH_MAX];
    if (!live.empty() && ::realpath(live.c_str(), livebuf)) live_real = livebuf;

    bool is_live = (!live.empty() && real == live_real);
    if (is_live) {
        if (!allow_live) die("WRITE_SCOPE_DENIED", "refusing live Realm without --allow-live");
        std::string expected_parent = live_real.substr(0, live_real.find_last_of('/'));
        if (real_parent != expected_parent) die("UNSAFE_PATH", "live parent mismatch: " + real_parent);
    }
    else {
        if (!allow_copy) die("WRITE_SCOPE_DENIED", "refusing non-live Realm without --allow-copy");
    }
}

struct FieldValue {
    std::string type; // string|binary|int|double|bool|null|other
    std::string str;
    std::string bin;
    int64_t i = 0;
    double d = 0;
    bool b = false;
};

std::string base64_decode(const std::string& in)
{
    auto val = [](unsigned char c) -> int {
        if (c >= 'A' && c <= 'Z') return c - 'A';
        if (c >= 'a' && c <= 'z') return c - 'a' + 26;
        if (c >= '0' && c <= '9') return c - '0' + 52;
        if (c == '+') return 62;
        if (c == '/') return 63;
        return -1;
    };
    std::string out;
    int buf = 0;
    int bits = 0;
    for (unsigned char c : in) {
        if (c == '=' || c == '\n' || c == '\r') continue;
        int v = val(c);
        if (v < 0) die("INVALID_ARGUMENT", "invalid base64 input");
        buf = (buf << 6) | v;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out.push_back(static_cast<char>((buf >> bits) & 0xFF));
        }
    }
    return out;
}

std::string base64_encode(const std::string& in)
{
    static const char* tbl = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    size_t i = 0;
    while (i + 2 < in.size()) {
        unsigned int n = (static_cast<unsigned char>(in[i]) << 16) | (static_cast<unsigned char>(in[i + 1]) << 8) |
                         static_cast<unsigned char>(in[i + 2]);
        out.push_back(tbl[(n >> 18) & 63]);
        out.push_back(tbl[(n >> 12) & 63]);
        out.push_back(tbl[(n >> 6) & 63]);
        out.push_back(tbl[n & 63]);
        i += 3;
    }
    if (i + 1 == in.size()) {
        unsigned int n = static_cast<unsigned char>(in[i]) << 16;
        out.push_back(tbl[(n >> 18) & 63]);
        out.push_back(tbl[(n >> 12) & 63]);
        out += "==";
    }
    else if (i + 2 == in.size()) {
        unsigned int n = (static_cast<unsigned char>(in[i]) << 16) | (static_cast<unsigned char>(in[i + 1]) << 8);
        out.push_back(tbl[(n >> 18) & 63]);
        out.push_back(tbl[(n >> 12) & 63]);
        out.push_back(tbl[(n >> 6) & 63]);
        out.push_back('=');
    }
    return out;
}

FieldValue get_value(realm_t* realm, realm_object_t* obj, realm_property_key_t key)
{
    realm_value_t v {};
    if (!realm_get_value(obj, key, &v)) die("REALM_ERROR", "realm_get_value failed: " + realm_error_text());
    FieldValue f;
    switch (v.type) {
        case RLM_TYPE_STRING:
            f.type = "string";
            f.str = std::string(v.string.data ? v.string.data : "", v.string.size);
            break;
        case RLM_TYPE_BINARY:
            f.type = "binary";
            f.bin = std::string(v.binary.data ? reinterpret_cast<const char*>(v.binary.data) : "", v.binary.size);
            break;
        case RLM_TYPE_INT:
            f.type = "int";
            f.i = v.integer;
            break;
        case RLM_TYPE_DOUBLE:
            f.type = "double";
            f.d = v.dnum;
            break;
        case RLM_TYPE_BOOL:
            f.type = "bool";
            f.b = v.boolean;
            break;
        case RLM_TYPE_NULL:
            f.type = "null";
            break;
        default:
            f.type = "other";
            break;
    }
    return f;
}

struct Prop {
    std::string name;
    realm_property_key_t key = 0;
    realm_property_type_e type = RLM_PROPERTY_TYPE_INT;
    int flags = 0;
};

Prop lookup_prop(realm_t* realm, realm_class_key_t cls, const std::string& name)
{
    bool found = false;
    realm_property_info_t info {};
    if (!realm_find_property(realm, cls, name.c_str(), &found, &info)) {
        die("REALM_ERROR", "realm_find_property failed for " + name + ": " + realm_error_text());
    }
    if (!found) die("SCHEMA_UNSUPPORTED", "property not found: " + name);
    Prop p;
    p.name = name;
    p.key = info.key;
    p.type = info.type;
    p.flags = info.flags;
    return p;
}

realm_value_t pkv_from_string(const std::string& s)
{
    realm_value_t v {};
    v.type = RLM_TYPE_STRING;
    v.string = {s.data(), s.size()};
    return v;
}

realm_class_key_t require_class(realm_t* realm, const std::string& name)
{
    bool found = false;
    realm_class_info_t cls {};
    if (!realm_find_class(realm, name.c_str(), &found, &cls) || !found) {
        die("SCHEMA_UNSUPPORTED", "class not found: " + name);
    }
    return cls.key;
}

void verify_schema(realm_t* realm, uint64_t& out_schema, int& out_format)
{
    realm::SharedRealm sr;
    _realm_get_native_ptr(realm, &sr, sizeof(realm::SharedRealm));
    if (!sr) die("REALM_ERROR", "native shared realm null");
    realm::Group& g = sr->read_group();
    out_format = realm::_impl::GroupFriend::get_file_format_version(g);
    out_schema = realm::ObjectStore::get_schema_version(g);
    if (out_format != kExpectedFormat) die("FORMAT_UNSUPPORTED", "opened format is not 23");
    if (!is_supported_schema(out_schema)) {
        die("SCHEMA_UNSUPPORTED", "opened schema is not one of 25101000101, 26081900101");
    }
}

enum class VKind { NUL, STR, INT, DOUBLE, BOOL, BIN };
struct Val {
    VKind kind = VKind::NUL;
    std::string s;
    int64_t i = 0;
    double d = 0;
    bool b = false;
};

Val parse_val(const std::string& kind, const std::string& raw)
{
    Val v;
    if (kind == "null") {
        v.kind = VKind::NUL;
    }
    else if (kind == "string") {
        v.kind = VKind::STR;
        v.s = raw;
    }
    else if (kind == "int") {
        v.kind = VKind::INT;
        char* end = nullptr;
        errno = 0;
        long long x = std::strtoll(raw.c_str(), &end, 10);
        if (errno || !end || *end) die("INVALID_ARGUMENT", "bad int value: " + raw);
        v.i = static_cast<int64_t>(x);
    }
    else if (kind == "double") {
        v.kind = VKind::DOUBLE;
        char* end = nullptr;
        errno = 0;
        double x = std::strtod(raw.c_str(), &end);
        if (errno || !end || *end || !std::isfinite(x)) die("INVALID_ARGUMENT", "bad double value: " + raw);
        v.d = x;
    }
    else if (kind == "bool") {
        v.kind = VKind::BOOL;
        if (raw == "1" || raw == "true") v.b = true;
        else if (raw == "0" || raw == "false") v.b = false;
        else die("INVALID_ARGUMENT", "bad bool value: " + raw);
    }
    else {
        die("INVALID_ARGUMENT", "unknown value kind: " + kind);
    }
    return v;
}

bool val_matches_schema(const Val& v, const Prop& p)
{
    switch (v.kind) {
        case VKind::NUL: return (p.flags & RLM_PROPERTY_NULLABLE) != 0;
        case VKind::STR: return p.type == RLM_PROPERTY_TYPE_STRING;
        case VKind::INT: return p.type == RLM_PROPERTY_TYPE_INT;
        case VKind::DOUBLE: return p.type == RLM_PROPERTY_TYPE_DOUBLE;
        case VKind::BOOL: return p.type == RLM_PROPERTY_TYPE_BOOL;
        case VKind::BIN: return p.type == RLM_PROPERTY_TYPE_BINARY;
    }
    return false;
}

realm_value_t to_realm_value(const Val& v)
{
    realm_value_t out {};
    switch (v.kind) {
        case VKind::NUL:
            out.type = RLM_TYPE_NULL;
            break;
        case VKind::STR:
            out.type = RLM_TYPE_STRING;
            out.string = {v.s.data(), v.s.size()};
            break;
        case VKind::INT:
            out.type = RLM_TYPE_INT;
            out.integer = v.i;
            break;
        case VKind::DOUBLE:
            out.type = RLM_TYPE_DOUBLE;
            out.dnum = v.d;
            break;
        case VKind::BOOL:
            out.type = RLM_TYPE_BOOL;
            out.boolean = v.b;
            break;
        case VKind::BIN:
            out.type = RLM_TYPE_BINARY;
            out.binary = {reinterpret_cast<const uint8_t*>(v.s.data()), v.s.size()};
            break;
    }
    return out;
}

bool field_equals(const FieldValue& cur, const Val& exp)
{
    switch (exp.kind) {
        case VKind::NUL: return cur.type == "null";
        case VKind::STR: return cur.type == "string" && cur.str == exp.s;
        case VKind::INT: return cur.type == "int" && cur.i == exp.i;
        case VKind::DOUBLE: return cur.type == "double" && cur.d == exp.d;
        case VKind::BOOL: return cur.type == "bool" && cur.b == exp.b;
        case VKind::BIN: return cur.type == "binary" && cur.bin == exp.s;
    }
    return false;
}

std::string field_json(const FieldValue& f)
{
    if (f.type == "string") return "\"" + json_escape(f.str) + "\"";
    if (f.type == "binary") return "\"" + base64_encode(f.bin) + "\"";
    if (f.type == "int") return std::to_string(f.i);
    if (f.type == "double") {
        std::ostringstream o;
        o << std::setprecision(17) << f.d;
        return o.str();
    }
    if (f.type == "bool") return f.b ? "true" : "false";
    if (f.type == "null") return "null";
    return "\"<other>\"";
}

std::string header_json(const HeaderInfo& h)
{
    std::ostringstream o;
    o << "{\"slots\":[" << h.slot[0] << "," << h.slot[1] << "],\"flags\":" << h.flags
      << ",\"selector\":" << h.selector << ",\"current\":" << h.current << "}";
    return o.str();
}

int cmd_info(const std::string& path)
{
    check_regular_file(path, /*allow_live=*/true, /*allow_copy=*/true);
    HeaderInfo h = read_header(path);
    require_format23(h);

    realm::Group g(path);
    uint64_t schema = realm::ObjectStore::get_schema_version(g);
    if (!is_supported_schema(schema)) die("SCHEMA_UNSUPPORTED", "unexpected schema version");

    std::ostringstream out;
    out << "{\"ok\":true,\"path\":\"" << json_escape(path) << "\",";
    out << "\"header\":" << header_json(h) << ",";
    out << "\"fileFormatVersion\":" << realm::_impl::GroupFriend::get_file_format_version(g) << ",";
    out << "\"schemaVersion\":" << schema << ",\"tables\":[";
    auto keys = g.get_table_keys();
    size_t total = 0;
    bool first = true;
    for (auto k : keys) {
        auto name = g.get_table_name(k);
        auto t = g.get_table(k);
        size_t rows = t->size();
        total += rows;
        if (!first) out << ",";
        first = false;
        out << "{\"name\":\"" << json_escape(std::string(name)) << "\",\"rows\":" << rows << "}";
    }
    out << "],\"tableCount\":" << keys.size() << ",\"totalRows\":" << total << "}\n";
    std::cout << out.str();
    return 0;
}

int cmd_dump(const std::string& path, const std::string& out_path)
{
    check_regular_file(path, /*allow_live=*/true, /*allow_copy=*/true);
    HeaderInfo h = read_header(path);
    require_format23(h);

    realm::Group g(path);
    uint64_t schema = realm::ObjectStore::get_schema_version(g);
    if (!is_supported_schema(schema)) die("SCHEMA_UNSUPPORTED", "unexpected schema version");

    std::ofstream ofs(out_path, std::ios::binary | std::ios::trunc);
    if (!ofs) die("IO_ERROR", "cannot open dump output");
    g.to_json(ofs);
    ofs.close();
    if (!ofs) die("IO_ERROR", "dump write failed");

    std::cout << "{\"ok\":true,\"dump\":\"" << json_escape(out_path) << "\",\"format\":"
              << realm::_impl::GroupFriend::get_file_format_version(g) << ",\"schemaVersion\":" << schema << "}\n";
    return 0;
}

struct WriteArgs {
    std::string op;
    std::string realm;
    bool allow_live = false;
    bool allow_copy = false;
    std::string expected_sha256;
    std::string cls;
    std::string pk;
    std::string touch_pk;
    std::string touch_field;
    std::string account_pk;
    std::string account_expect_price;
    std::string tx_file;
    std::map<std::string, Val> expect_fields;
    std::map<std::string, Val> set_fields;
    // create-asset: parallel arrays of sort-row updates (all same length).
    std::vector<std::string> sort_pk;
    std::vector<std::string> sort_expect_account_ids;
    std::vector<std::string> sort_account_ids;
    std::vector<std::string> sort_book_json;
    std::vector<std::string> sort_modify_tp;
    std::vector<std::string> sort_timestamp;
};

WriteArgs parse_write_args(int argc, char** argv)
{
    WriteArgs a;
    a.op = argv[1];
    for (int i = 2; i < argc; ++i) {
        std::string flag = argv[i];
        auto need = [&](int count) {
            if (i + count >= argc) die("INVALID_ARGUMENT", "missing value for " + flag);
        };
        if (flag == "--realm") { need(1); a.realm = argv[++i]; }
        else if (flag == "--allow-live") a.allow_live = true;
        else if (flag == "--allow-copy") a.allow_copy = true;
        else if (flag == "--expected-sha256") { need(1); a.expected_sha256 = argv[++i]; }
        else if (flag == "--class") { need(1); a.cls = argv[++i]; }
        else if (flag == "--pKey") { need(1); a.pk = argv[++i]; }
        else if (flag == "--touch-pKey") { need(1); a.touch_pk = argv[++i]; }
        else if (flag == "--touch-field") { need(1); a.touch_field = argv[++i]; }
        else if (flag == "--account-pKey") { need(1); a.account_pk = argv[++i]; }
        else if (flag == "--account-expect-price") { need(1); a.account_expect_price = argv[++i]; }
        else if (flag == "--tx-file") { need(1); a.tx_file = argv[++i]; }
        else if (flag == "--sort-pKey") { need(1); a.sort_pk.push_back(argv[++i]); }
        else if (flag == "--sort-expect-account-ids") { need(1); a.sort_expect_account_ids.push_back(argv[++i]); }
        else if (flag == "--sort-account-ids") { need(1); a.sort_account_ids.push_back(argv[++i]); }
        else if (flag == "--sort-book-json") { need(1); a.sort_book_json.push_back(argv[++i]); }
        else if (flag == "--sort-modify-tp") { need(1); a.sort_modify_tp.push_back(argv[++i]); }
        else if (flag == "--sort-timestamp") { need(1); a.sort_timestamp.push_back(argv[++i]); }
        else if (flag.rfind("--expect-", 0) == 0) {
            std::string kind = flag.substr(9);
            need(kind == "null" ? 1 : 2);
            std::string field = argv[++i];
            std::string raw = kind == "null" ? "" : argv[++i];
            if (a.expect_fields.count(field)) die("INVALID_ARGUMENT", "duplicate --expect field: " + field);
            a.expect_fields[field] = parse_val(kind, raw);
        }
        else if (flag.rfind("--set-", 0) == 0) {
            std::string kind = flag.substr(6);
            need(kind == "null" ? 1 : 2);
            std::string field = argv[++i];
            std::string raw = kind == "null" ? "" : argv[++i];
            if (a.set_fields.count(field)) die("INVALID_ARGUMENT", "duplicate --set field: " + field);
            a.set_fields[field] = parse_val(kind, raw);
        }
        else {
            die("INVALID_ARGUMENT", "unknown argument: " + flag);
        }
    }
    return a;
}

realm_t* open_writer_realm(const WriteArgs& a, int& out_format, uint64_t& out_schema)
{
    if (a.realm.empty()) die("INVALID_ARGUMENT", "--realm is required");
    if (a.expected_sha256.empty()) die("INVALID_ARGUMENT", "--expected-sha256 is required");
    check_regular_file(a.realm, a.allow_live, a.allow_copy);
    if (!a.allow_live && !a.allow_copy) die("WRITE_SCOPE_DENIED", "pass --allow-live or --allow-copy");

    std::string before_sha = sha256_hex_file(a.realm);
    if (before_sha != a.expected_sha256) {
        die("REALM_CHANGED", "Realm SHA-256 does not match the expected snapshot hash");
    }
    HeaderInfo before_h = read_header(a.realm);
    require_format23(before_h);

    realm_config_t* cfg = realm_config_new();
    realm_config_set_path(cfg, a.realm.c_str());
    realm_config_set_disable_format_upgrade(cfg, true);
    realm_config_set_automatic_change_notifications(cfg, true);
    realm_config_set_cached(cfg, false);
    realm_t* realm = realm_open(cfg);
    if (!realm) {
        std::string e = realm_error_text();
        realm_release(cfg);
        die("REALM_OPEN_FAILED", "realm_open failed: " + e);
    }
    // The opened realm owns its config internally; the temporary config can be released now.
    realm_release(cfg);
    verify_schema(realm, out_schema, out_format);
    return realm;
}

bool valid_tag_keys(const std::string& s);
bool valid_location_info(const std::string& s);
bool is_strict_decimal(const std::string& s);

int cmd_update(const WriteArgs& a)
{
    int format = 0;
    uint64_t schema = 0;
    if (a.cls != "ICRecordModel" && a.cls != "ICAssetModel") {
        die("WRITE_SCOPE_DENIED", "--class must be ICRecordModel or ICAssetModel");
    }
    if (a.pk.empty()) die("INVALID_ARGUMENT", "--pKey is required");
    if (a.set_fields.empty()) die("INVALID_ARGUMENT", "at least one --set-* field is required");

    realm_t* realm = open_writer_realm(a, format, schema);
    auto cleanup = [&]() { realm_release(realm); };

    realm_class_key_t cls_key = require_class(realm, a.cls);

    // Value-kind whitelist for updates.
    const std::set<std::string> record_set_allow = {
        "price", "remark", "timestamp", "modifyTp", "syncStatus", "status", "mutipleBookPkey",
        "typePkey", "typeIconTitle", "typeIconName", "accountID", "currency", "rates",
        "tagKeys", "isNotCountOutcome", "isNoCountBudget", "locationName", "locationShortName", "locationInfo",
        "discountPrice"
    };
    const std::set<std::string> asset_set_allow = {"accountName", "modifyTp", "syncStatus"};
    const auto& allowed = (a.cls == "ICRecordModel") ? record_set_allow : asset_set_allow;

    std::map<std::string, Prop> props;
    auto validate_fields = [&](const std::map<std::string, Val>& fields, bool is_set) {
        for (const auto& [name, val] : fields) {
            Prop p = lookup_prop(realm, cls_key, name);
            if (is_set && !allowed.count(name)) die("WRITE_SCOPE_DENIED", "field is not writable by this command: " + name);
            if (!val_matches_schema(val, p)) {
                die("INVALID_ARGUMENT", "value kind does not match schema for " + name);
            }
            props[name] = p;
        }
    };
    validate_fields(a.expect_fields, false);
    validate_fields(a.set_fields, true);
    if (a.cls == "ICRecordModel") props["type"] = lookup_prop(realm, cls_key, "type");
    if (!a.touch_pk.empty()) props["__touch_price"] = lookup_prop(realm, require_class(realm, "ICRecordModel"), "price");

    if (a.cls == "ICRecordModel") {
        // Only a status=2 soft delete may be written, and only with syncStatus=0 + modifyTp.
        auto st = a.set_fields.find("status");
        if (st != a.set_fields.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2) {
                die("WRITE_SCOPE_DENIED", "status may only be set to 2 (soft delete)");
            }
            auto ss = a.set_fields.find("syncStatus");
            auto mt = a.set_fields.find("modifyTp");
            if (ss == a.set_fields.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == a.set_fields.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }

    if (a.cls == "ICRecordModel") {
        auto tk = a.set_fields.find("tagKeys");
        if (tk != a.set_fields.end()) {
            if (tk->second.kind != VKind::NUL && tk->second.kind != VKind::STR)
                die("INVALID_ARGUMENT", "tagKeys must be null or string");
            if (tk->second.kind == VKind::STR && !valid_tag_keys(tk->second.s))
                die("INVALID_ARGUMENT", "tagKeys must be empty or '#'-joined uppercase pKeys with no empty tokens");
        }
        auto loc = a.set_fields.find("locationInfo");
        if (loc != a.set_fields.end() && loc->second.kind != VKind::NUL) {
            if (loc->second.kind != VKind::STR || !valid_location_info(loc->second.s))
                die("INVALID_ARGUMENT", "locationInfo must be null or 'latitude,longitude' in range");
        }
        auto dp = a.set_fields.find("discountPrice");
        if (dp != a.set_fields.end() && dp->second.kind != VKind::NUL) {
            if (dp->second.kind != VKind::STR ||
                (!dp->second.s.empty() && (!is_strict_decimal(dp->second.s) || dp->second.s[0] == '-')))
                die("INVALID_ARGUMENT", "discountPrice must be null, empty, or a non-negative strict decimal string");
        }
    }

    if (!a.touch_pk.empty()) {
        if (a.touch_field != "price") die("WRITE_SCOPE_DENIED", "only the same-value price touch is supported");
    }
    else if (!a.touch_field.empty()) {
        die("INVALID_ARGUMENT", "--touch-field requires --touch-pKey");
    }

    if (!realm_begin_write(realm)) {
        std::string e = realm_error_text();
        cleanup();
        die("REALM_WRITE_FAILED", "realm_begin_write failed: " + e);
    }

    realm_value_t pkv {};
    pkv.type = RLM_TYPE_STRING;
    pkv.string = {a.pk.c_str(), a.pk.size()};
    bool found = false;
    realm_object_t* obj = realm_object_find_with_primary_key(realm, cls_key, pkv, &found);
    if (!obj || !found) {
        realm_rollback(realm);
        cleanup();
        die("TARGET_NOT_FOUND", "target object not found: " + a.pk);
    }

    auto fail_rollback = [&](const std::string& code, const std::string& msg) {
        realm_rollback(realm);
        if (obj) realm_release(obj);
        realm_release(realm);
        die(code, msg);
    };

    // Read current values of everything we expect; check inside the transaction.
    std::map<std::string, FieldValue> before_expected;
    for (const auto& [name, val] : a.expect_fields) {
        FieldValue cur = get_value(realm, obj, props.at(name).key);
        if (!field_equals(cur, val)) {
            fail_rollback("LOCK_MISMATCH", "optimistic lock mismatch on field: " + name);
        }
        before_expected[name] = cur;
    }

    if (a.cls == "ICRecordModel") {
        // Never allow editing non-simple record types.
        FieldValue tv = get_value(realm, obj, props.at("type").key);
        if (tv.type != "int" || (tv.i != 0 && tv.i != 1)) {
            fail_rollback("UNSUPPORTED_RECORD_TYPE", "only type 0/1 records may be modified");
        }
        if (a.set_fields.count("discountPrice") && tv.i != 0) {
            fail_rollback("UNSUPPORTED_RECORD_TYPE", "discountPrice is only supported on type=0 expense records");
        }
    }

    // Snapshot "before" values for all set fields too.
    std::map<std::string, FieldValue> before_set;
    for (const auto& [name, val] : a.set_fields) {
        before_set[name] = get_value(realm, obj, props.at(name).key);
    }

    // Apply mutations.
    for (const auto& [name, val] : a.set_fields) {
        realm_value_t rv = to_realm_value(val);
        if (!realm_set_value(obj, props.at(name).key, rv, false)) {
            fail_rollback("REALM_WRITE_FAILED", "realm_set_value failed for " + name + ": " + realm_error_text());
        }
    }

    // Optional same-value write-back on a related record (refresh trigger for account rename).
    std::string touch_before;
    std::string touch_after;
    if (!a.touch_pk.empty()) {
        realm_class_key_t rec_key = require_class(realm, "ICRecordModel");
        realm_object_t* tobj = realm_object_find_with_primary_key(realm, rec_key, pkv_from_string(a.touch_pk), &found);
        if (!tobj || !found) {
            fail_rollback("TOUCH_RECORD_NOT_FOUND", "touch record not found: " + a.touch_pk);
        }
        auto tkey = props.at("__touch_price").key;
        FieldValue cur = get_value(realm, tobj, tkey);
        if (cur.type != "string") {
            realm_release(tobj);
            fail_rollback("WRITE_SCOPE_DENIED", "touch field is not a string");
        }
        touch_before = cur.str;
        // Re-assign the exact existing string value (owned copy) - creates a
        // collection modification without changing any business field.
        std::string copy = cur.str;
        realm_value_t rv {};
        rv.type = RLM_TYPE_STRING;
        rv.string = {copy.data(), copy.size()};
        if (!realm_set_value(tobj, tkey, rv, false)) {
            realm_release(tobj);
            fail_rollback("REALM_WRITE_FAILED", "same-value touch failed: " + realm_error_text());
        }
        realm_release(tobj);
        touch_after = touch_before;
    }

    if (!realm_commit(realm)) {
        std::string e = realm_error_text();
        if (obj) realm_release(obj);
        cleanup();
        die("REALM_COMMIT_FAILED", "realm_commit failed: " + e);
    }
    if (obj) realm_release(obj);

    // Read back after commit.
    bool found2 = false;
    obj = realm_object_find_with_primary_key(realm, cls_key, pkv, &found2);
    if (!obj || !found2) {
        cleanup();
        die("READBACK_FAILED", "post-commit readback: target not found");
    }
    std::ostringstream out;
    out << "{\"ok\":true,\"op\":\"update\",\"class\":\"" << json_escape(a.cls) << "\",\"pKey\":\""
        << json_escape(a.pk) << "\",\"before\":{";
    bool first = true;
    for (const auto& [name, fv] : before_set) {
        if (!first) out << ",";
        first = false;
        out << "\"" << json_escape(name) << "\":" << field_json(fv);
    }
    // Also include locked fields' before values (useful for evidence).
    for (const auto& [name, fv] : before_expected) {
        if (before_set.count(name)) continue;
        if (!first) out << ",";
        first = false;
        out << "\"" << json_escape(name) << "\":" << field_json(fv);
    }
    out << "},\"after\":{";
    first = true;
    for (const auto& [name, val] : a.set_fields) {
        if (!first) out << ",";
        first = false;
        FieldValue fv = get_value(realm, obj, props.at(name).key);
        out << "\"" << json_escape(name) << "\":" << field_json(fv);
    }
    for (const auto& [name, val] : a.expect_fields) {
        if (a.set_fields.count(name)) continue;
        if (!first) out << ",";
        first = false;
        FieldValue fv = get_value(realm, obj, props.at(name).key);
        out << "\"" << json_escape(name) << "\":" << field_json(fv);
    }
    out << "}";
    if (!a.touch_pk.empty()) {
        out << ",\"touch\":{\"pKey\":\"" << json_escape(a.touch_pk) << "\",\"field\":\"" << json_escape(a.touch_field)
            << "\",\"before\":\"" << json_escape(touch_before) << "\",\"after\":\"" << json_escape(touch_after) << "\"}";
    }
    realm_release(obj);
    cleanup();

    HeaderInfo after_h = read_header(a.realm);
    require_format23(after_h);
    out << ",\"headerAfter\":" << header_json(after_h) << ",\"format\":" << format
        << ",\"schemaVersion\":" << schema << ",\"sha256Before\":\"" << a.expected_sha256 << "\"}\n";
    std::cout << out.str();
    return 0;
}

int cmd_create_balance_anchor(const WriteArgs& a)
{
    int format = 0;
    uint64_t schema = 0;
    if (a.pk.empty()) die("INVALID_ARGUMENT", "--pKey is required");
    if (a.account_pk.empty()) die("INVALID_ARGUMENT", "--account-pKey is required");
    if (a.account_expect_price.empty()) die("INVALID_ARGUMENT", "--account-expect-price is required");
    if (a.set_fields.empty()) die("INVALID_ARGUMENT", "complete record fields are required");

    realm_t* realm = open_writer_realm(a, format, schema);
    auto cleanup = [&]() { realm_release(realm); };

    realm_class_key_t rec_key = require_class(realm, "ICRecordModel");
    realm_class_key_t asset_key = require_class(realm, "ICAssetModel");

    std::map<std::string, Prop> rec_props;
    for (const auto& [name, val] : a.set_fields) {
        Prop p = lookup_prop(realm, rec_key, name);
        if (!val_matches_schema(val, p)) die("INVALID_ARGUMENT", "value kind mismatch for " + name);
        rec_props[name] = p;
    }
    std::map<std::string, Prop> asset_props;
    for (const char* name : {"price", "currency", "status", "isHidden", "isArchieve"}) {
        asset_props[name] = lookup_prop(realm, asset_key, name);
    }
    // Required protocol invariants for a balance anchor.
    for (const char* req : {"type", "status", "syncStatus", "assetUpdateType", "price", "remark",
                            "accountID", "currency", "timestamp", "modifyTp", "mutipleBookPkey", "typePkey"}) {
        if (!a.set_fields.count(req)) die("INVALID_ARGUMENT", std::string("missing required field: ") + req);
    }
    auto int_field = [&](const char* name) {
        const Val& v = a.set_fields.at(name);
        if (v.kind != VKind::INT) die("INVALID_ARGUMENT", std::string("field must be int: ") + name);
        return v.i;
    };
    auto is_null_field = [&](const char* name) { return a.set_fields.at(name).kind == VKind::NUL; };
    if (int_field("type") != 2) die("INVALID_ARGUMENT", "balance anchor must have type=2");
    if (int_field("status") != 1) die("INVALID_ARGUMENT", "balance anchor must have status=1");
    if (int_field("syncStatus") != 0) die("INVALID_ARGUMENT", "balance anchor must have syncStatus=0");
    if (int_field("assetUpdateType") != 0) die("INVALID_ARGUMENT", "balance anchor must have assetUpdateType=0");
    if (!is_null_field("mutipleBookPkey")) die("INVALID_ARGUMENT", "balance anchor must have null book");
    if (!is_null_field("typePkey")) die("INVALID_ARGUMENT", "balance anchor must have null category");
    if (a.set_fields.at("price").kind != VKind::STR || a.set_fields.at("price").s.empty())
        die("INVALID_ARGUMENT", "price must be a non-empty string");
    if (a.set_fields.at("remark").kind != VKind::STR || a.set_fields.at("remark").s.empty())
        die("INVALID_ARGUMENT", "remark must be a non-empty string");
    if (a.set_fields.at("accountID").kind != VKind::STR || a.set_fields.at("accountID").s != a.account_pk)
        die("INVALID_ARGUMENT", "record accountID must equal --account-pKey");
    if (a.set_fields.at("currency").kind != VKind::STR || a.set_fields.at("currency").s.empty())
        die("INVALID_ARGUMENT", "currency must be a non-empty string");
    if (a.set_fields.at("timestamp").kind != VKind::DOUBLE || a.set_fields.at("timestamp").d <= 0)
        die("INVALID_ARGUMENT", "timestamp must be a positive double");
    if (a.set_fields.at("modifyTp").kind != VKind::DOUBLE || a.set_fields.at("modifyTp").d <= 0)
        die("INVALID_ARGUMENT", "modifyTp must be a positive double");
    if (a.set_fields.count("combinationFlag") && int_field("combinationFlag") != 0)
        die("INVALID_ARGUMENT", "balance anchor combinationFlag must be 0");

    if (!realm_begin_write(realm)) {
        std::string e = realm_error_text();
        cleanup();
        die("REALM_WRITE_FAILED", "realm_begin_write failed: " + e);
    }

    auto fail_rollback = [&](const std::string& code, const std::string& msg) {
        realm_rollback(realm);
        realm_release(realm);
        die(code, msg);
    };

    // Account must exist, be active, match the expected price/currency.
    realm_value_t akv = pkv_from_string(a.account_pk);
    bool afound = false;
    realm_object_t* aobj = realm_object_find_with_primary_key(realm, asset_key, akv, &afound);
    if (!aobj || !afound) fail_rollback("ACCOUNT_NOT_FOUND", "account not found: " + a.account_pk);
    auto get_asset = [&](const char* name) {
        auto it = asset_props.find(name);
        if (it == asset_props.end()) fail_rollback("SCHEMA_UNSUPPORTED", "missing asset property");
        return get_value(realm, aobj, it->second.key);
    };
    FieldValue cur_price = get_asset("price");
    FieldValue cur_cur = get_asset("currency");
    FieldValue cur_status = get_asset("status");
    FieldValue cur_hidden = get_asset("isHidden");
    FieldValue cur_arch = get_asset("isArchieve");
    if (cur_price.type != "string" || cur_price.str != a.account_expect_price) {
        realm_release(aobj);
        fail_rollback("LOCK_MISMATCH", "optimistic lock mismatch on account price");
    }
    if (cur_cur.type != "string" || cur_cur.str != a.set_fields.at("currency").s) {
        realm_release(aobj);
        fail_rollback("ACCOUNT_CURRENCY_MISMATCH", "record currency must equal account currency");
    }
    if (cur_status.type != "int" || cur_status.i != 1) {
        realm_release(aobj);
        fail_rollback("ACCOUNT_NOT_ACTIVE", "account status must be 1");
    }
    if ((cur_hidden.type == "bool" && cur_hidden.b) || (cur_arch.type == "bool" && cur_arch.b)) {
        realm_release(aobj);
        fail_rollback("ACCOUNT_NOT_ACTIVE", "account must not be hidden or archived");
    }

    // New pKey must not exist.
    realm_value_t pkv = pkv_from_string(a.pk);
    bool exists = false;
    realm_object_t* existing = realm_object_find_with_primary_key(realm, rec_key, pkv, &exists);
    if (existing) realm_release(existing);
    if (exists) {
        realm_release(aobj);
        fail_rollback("DUPLICATE_PKEY", "record pKey already exists: " + a.pk);
    }

    realm_object_t* robj = realm_object_create_with_primary_key(realm, rec_key, pkv);
    if (!robj) {
        std::string e = realm_error_text();
        realm_release(aobj);
        fail_rollback("REALM_WRITE_FAILED", "realm_object_create_with_primary_key failed: " + e);
    }
    for (const auto& [name, val] : a.set_fields) {
        if (name == "pKey") continue;
        realm_value_t rv = to_realm_value(val);
        if (!realm_set_value(robj, rec_props.at(name).key, rv, false)) {
            realm_release(aobj);
            realm_release(robj);
            fail_rollback("REALM_WRITE_FAILED", "realm_set_value failed for " + name + ": " + realm_error_text());
        }
    }

    // Update the derived account price in the same transaction (App does the
    // same: price changes only; account modifyTp/syncStatus stay untouched).
    std::string new_price = a.set_fields.at("price").s;
    {
        realm_value_t pv {};
        pv.type = RLM_TYPE_STRING;
        pv.string = {new_price.data(), new_price.size()};
        if (!realm_set_value(aobj, asset_props.at("price").key, pv, false)) {
            realm_release(aobj);
            realm_release(robj);
            fail_rollback("REALM_WRITE_FAILED", "account price update failed: " + realm_error_text());
        }
    }
    realm_release(aobj);

    if (!realm_commit(realm)) {
        std::string e = realm_error_text();
        realm_release(robj);
        cleanup();
        die("REALM_COMMIT_FAILED", "realm_commit failed: " + e);
    }
    realm_release(robj);

    // Read back.
    bool found2 = false;
    robj = realm_object_find_with_primary_key(realm, rec_key, pkv, &found2);
    if (!robj || !found2) {
        cleanup();
        die("READBACK_FAILED", "post-commit readback: anchor record not found");
    }
    std::ostringstream out;
    out << "{\"ok\":true,\"op\":\"create-balance-anchor\",\"pKey\":\"" << json_escape(a.pk) << "\",\"after\":{";
    bool first = true;
    for (const auto& [name, val] : a.set_fields) {
        if (name == "pKey") continue;
        if (!first) out << ",";
        first = false;
        FieldValue fv = get_value(realm, robj, rec_props.at(name).key);
        out << "\"" << json_escape(name) << "\":" << field_json(fv);
    }
    out << "},\"account\":{\"pKey\":\"" << json_escape(a.account_pk) << "\",\"before\":{\"price\":\""
        << json_escape(cur_price.str) << "\"},\"after\":{\"price\":\"" << json_escape(new_price) << "\"}}";
    realm_release(robj);

    // Verify the account price readback.
    bool afound2 = false;
    aobj = realm_object_find_with_primary_key(realm, asset_key, akv, &afound2);
    if (!aobj || !afound2) {
        cleanup();
        die("READBACK_FAILED", "post-commit readback: account not found");
    }
    FieldValue after_price = get_asset("price");
    realm_release(aobj);
    cleanup();
    if (after_price.type != "string" || after_price.str != new_price) {
        die("READBACK_FAILED", "post-commit readback: account price mismatch");
    }

    HeaderInfo after_h = read_header(a.realm);
    require_format23(after_h);
    out << ",\"headerAfter\":" << header_json(after_h) << ",\"format\":" << format
        << ",\"schemaVersion\":" << schema << ",\"sha256Before\":\"" << a.expected_sha256 << "\"}\n";
    std::cout << out.str();
    return 0;
}


bool is_strict_decimal(const std::string& s)
{
    if (s.empty()) return false;
    size_t i = 0;
    if (s[i] == '-') {
        ++i;
        if (i == s.size()) return false;
    }
    bool digits = false;
    while (i < s.size() && s[i] >= '0' && s[i] <= '9') {
        ++i;
        digits = true;
    }
    if (i < s.size() && s[i] == '.') {
        ++i;
        bool frac = false;
        while (i < s.size() && s[i] >= '0' && s[i] <= '9') {
            ++i;
            frac = true;
        }
        if (!frac) return false;
    }
    if (!digits || i != s.size()) return false;
    if (s == "-0" || s == "-0.0" || s == "-0.00") return false;
    return true;
}

// --------------------------------------------------------------------------- tx (multi-op transaction)
//
// Generic single-transaction command used by v0.6 tag / tag-group / category /
// account management.  The plan file is line-oriented:
//
//   update <class> <pKey> | create <class> <pKey> | delete <class> <pKey>
//   expect <kind> <field> [<token>]      (locks checked inside the transaction)
//   set    <kind> <field> [<token>]      (new values)
//
// <kind> is string|binary|int|double|bool|null.  string/binary tokens are
// standard base64; "-" means the empty string/binary.  Field names, classes and
// pKeys are ASCII without spaces.  New directives start a new object operation;
// expect/set lines belong to the most recent object operation.  All operations
// commit in one Realm write transaction (all-or-nothing).

struct TxOp {
    std::string op;
    std::string cls;
    std::string pk;
    std::map<std::string, Val> expect_fields;
    std::map<std::string, Val> set_fields;
};

std::string decode_tx_token(const std::string& token)
{
    if (token == "-") return "";
    return base64_decode(token);
}

Val parse_tx_val(const std::string& kind, const std::string& token)
{
    if (kind == "string") {
        Val v;
        v.kind = VKind::STR;
        v.s = decode_tx_token(token);
        return v;
    }
    if (kind == "binary") {
        Val v;
        v.kind = VKind::BIN;
        v.s = decode_tx_token(token);
        return v;
    }
    if (kind == "null") return Val{};
    if (kind == "int" || kind == "double" || kind == "bool") return parse_val(kind, token);
    die("INVALID_ARGUMENT", "unknown tx value kind: " + kind);
    return Val{};
}

std::vector<TxOp> parse_tx_file(const std::string& path)
{
    std::ifstream in(path);
    if (!in) die("INVALID_ARGUMENT", "cannot open tx file: " + path);
    std::vector<TxOp> ops;
    std::string line;
    int lineno = 0;
    while (std::getline(in, line)) {
        ++lineno;
        if (!line.empty() && line.back() == '\r') line.pop_back();
        std::istringstream iss(line);
        std::vector<std::string> tok;
        std::string t;
        while (iss >> t) tok.push_back(t);
        if (tok.empty()) continue;
        const std::string& head = tok[0];
        auto bad = [&](const std::string& msg) {
            die("INVALID_ARGUMENT", "tx line " + std::to_string(lineno) + ": " + msg);
        };
        if (head == "update" || head == "create" || head == "delete") {
            if (tok.size() != 3) bad("expected: " + head + " <class> <pKey>");
            TxOp op;
            op.op = head;
            op.cls = tok[1];
            op.pk = tok[2];
            if (op.pk.empty() || op.pk.size() > 512) bad("bad pKey");
            ops.push_back(op);
        }
        else if (head == "expect" || head == "set") {
            if (ops.empty()) bad("directive before any object operation");
            if (tok.size() < 3) bad("expected: " + head + " <kind> <field> [token]");
            const std::string& kind = tok[1];
            const std::string& field = tok[2];
            bool is_null = (kind == "null");
            if (is_null && tok.size() != 3) bad("null takes no value");
            if (!is_null && tok.size() != 4) bad("missing or extra value token");
            Val v = parse_tx_val(kind, is_null ? "" : tok[3]);
            auto& target = (head == "expect") ? ops.back().expect_fields : ops.back().set_fields;
            if (target.count(field)) bad("duplicate field: " + field);
            target[field] = v;
        }
        else {
            bad("unknown directive: " + head);
        }
    }
    if (ops.empty()) die("INVALID_ARGUMENT", "tx file contains no operations");
    return ops;
}

bool is_upper_uuid(const std::string& s)
{
    if (s.size() != 36) return false;
    for (size_t i = 0; i < s.size(); ++i) {
        char c = s[i];
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (c != '-') return false;
        }
        else if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'F'))) {
            return false;
        }
    }
    return true;
}

bool is_hex_color(const std::string& s)
{
    if (s.empty()) return true;
    if (s.size() != 7 && s.size() != 9) return false;
    if (s[0] != '#') return false;
    for (size_t i = 1; i < s.size(); ++i) {
        char c = s[i];
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) return false;
    }
    return true;
}

bool valid_tag_keys(const std::string& s)
{
    if (s.empty()) return true;
    if (s.front() == '#' || s.back() == '#') return false;
    size_t start = 0;
    while (start <= s.size()) {
        size_t pos = s.find('#', start);
        std::string token = (pos == std::string::npos) ? s.substr(start) : s.substr(start, pos - start);
        if (!is_upper_uuid(token)) return false;
        if (pos == std::string::npos) break;
        start = pos + 1;
        if (start == s.size()) return false;
    }
    return true;
}

bool parse_plain_double(const std::string& token, double& out)
{
    if (token.empty()) return false;
    size_t i = 0;
    if (token[0] == '-') i = 1;
    if (i >= token.size()) return false;
    bool digits = false;
    bool dot = false;
    for (; i < token.size(); ++i) {
        char c = token[i];
        if (c >= '0' && c <= '9') { digits = true; continue; }
        if (c == '.' && !dot) { dot = true; continue; }
        return false;
    }
    if (!digits) return false;
    char* end = nullptr;
    errno = 0;
    double v = std::strtod(token.c_str(), &end);
    if (errno || !end || *end || !std::isfinite(v)) return false;
    out = v;
    return true;
}

bool valid_location_info(const std::string& s)
{
    size_t comma = s.find(',');
    if (comma == std::string::npos || s.find(',', comma + 1) != std::string::npos) return false;
    double lat = 0, lng = 0;
    if (!parse_plain_double(s.substr(0, comma), lat)) return false;
    if (!parse_plain_double(s.substr(comma + 1), lng)) return false;
    if (lat < -90.0 || lat > 90.0 || lng < -180.0 || lng > 180.0) return false;
    return true;
}

const std::set<std::string>& tx_classes()
{
    static const std::set<std::string> classes = {
        "ICRecordModel", "ICAssetModel", "ICRecordTypeModelV2",
        "ICRecordTagModel", "ICRecordTagGroupModel", "ICAssetSortModel",
        "ICSavingRecordModel", "ICBudgetModel", "ICMutipleBookModel",
        "PSRegularAccountingModel", "ICTempleteModel",
    };
    return classes;
}

const std::set<std::string>& tx_set_allow(const std::string& cls)
{
    static const std::map<std::string, std::set<std::string>> allow = {
        {"ICRecordModel", {"price", "remark", "timestamp", "modifyTp", "syncStatus", "status", "mutipleBookPkey",
                           "typePkey", "typeIconTitle", "typeIconName", "accountID", "fromAccountID", "toAccountID",
                           "claimStatusType", "claimId", "isCustomClaim", "realClaimPrice", "claimRemark",
                           "discountPrice", "refundPrice", "refundRelatedPkey", "refundStatusType",
                           "feePrice", "feeRelatedPkey", "feeInAssetPkey",
                           "combinationFlag", "combinationRelatedPkey",
                           "currency", "rates", "tagKeys", "isNotCountOutcome", "isNoCountBudget",
                           "locationName", "locationShortName", "locationInfo"}},
        {"ICAssetModel", {"accountName", "modifyTp", "syncStatus", "classifyName", "iconColorHex", "groupId",
                          "isArchieve", "isNoCount", "isHiddenCount", "status", "borrowStartTp", "borrowEndTp",
                          "remark", "price", "installmentPrice"}},
        {"ICRecordTypeModelV2", {"title", "imageName", "iconStyle", "iconColorHex", "isDeleted", "isArchived",
                                 "index", "modifyTp", "syncStatus", "customIconUrl"}},
        {"ICRecordTagModel", {"title", "index", "groupId", "colorhex", "isArchived", "modifyTp", "syncStatus"}},
        {"ICRecordTagGroupModel", {"title", "index", "isArchived", "modifyTp", "syncStatus"}},
        {"ICAssetSortModel", {"accountIDs", "bookAccountIDsJson", "modifyTp", "timestamp", "syncStatus"}},
        {"ICSavingRecordModel", {"planName", "iconName", "iconColorHex", "iconStyle", "depositPrice", "targetPrice",
                                 "savedPrice", "startPrice", "deltaPrice", "relatedJson", "clickjs", "isArchived",
                                 "status", "modifyTp", "syncStatus", "endTp", "continuousTime", "cycleType",
                                 "enableTransfer"}},
        {"ICBudgetModel", {"budget", "categoryBudgets", "noCountCategory", "isDefault", "status", "modifyTp",
                           "syncStatus", "timestamp"}},
        {"ICMutipleBookModel", {"title", "isArchived", "status", "modifyTp", "syncStatus"}},
        {"PSRegularAccountingModel", {"name", "repeatType", "startTimestamp", "endTimestamp", "repeatDays", "symbol",
                                      "workingTp", "price", "accountID", "currency", "mutipleBookPkey", "typePkey",
                                      "remark", "typeIconTitle", "toAccountID", "typeIconName", "feePrice",
                                      "feeAccountID", "discountPrice", "discountAccountID", "isClaim", "isNoCount",
                                      "isNoBudge", "isArchived", "isPaused", "type", "interval", "maxCount",
                                      "tagKeys", "status", "modifyTp", "syncStatus"}},
        {"ICTempleteModel", {"type", "sourceType", "templateName", "price", "typeIconName", "typeIconTitle",
                             "typePkey", "remark", "currency", "feePrice", "discountPrice", "mutipleBookPkey",
                             "accountID", "fromAccountID", "toAccountID", "recordArchivedString", "canClaim",
                             "index", "isHidden", "status", "modifyTp", "syncStatus"}},
    };
    auto it = allow.find(cls);
    if (it == allow.end()) die("WRITE_SCOPE_DENIED", "class is not writable by tx: " + cls);
    return it->second;
}

const std::set<std::string>& tx_create_allow(const std::string& cls)
{
    static const std::map<std::string, std::set<std::string>> allow = {
        {"ICRecordTagModel", {"modifyTp", "syncStatus", "status", "timestamp", "title", "index", "groupId",
                              "colorhex", "isArchived"}},
        {"ICRecordTagGroupModel", {"modifyTp", "syncStatus", "status", "timestamp", "title", "index", "isArchived"}},
        {"ICRecordTypeModelV2", {"modifyTp", "syncStatus", "status", "timestamp", "index", "type", "title",
                                 "imageName", "bookId", "iconColorHex", "iconStyle", "customIconUrl", "level",
                                 "releatedTypePkey", "isDefault", "isDeleted", "isArchived"}},
        {"ICAssetModel", {"modifyTp", "syncStatus", "status", "timestamp", "depositType", "accountType", "price",
                          "classifyName", "accountName", "debtLimit", "remark", "iconColorHex", "repaymentDate",
                          "customIconUrl", "billDate", "noInterestDateNumber", "isNoCount", "isHiddenCount",
                          "noUsedToRecord", "shouldAlarm", "alarmTime", "extraDays", "isHidden", "isArchieve",
                          "isCountBillDate", "currency", "installmentPrice", "loanType", "rateString", "loanPrice",
                          "loanInterestPrice", "loanTotalPrice", "loanCount", "loanHandledCount",
                          "loanPerMonthPrices", "loanPerMonthInterestPrices", "loanPerMonthPrinciplePrices",
                          "loanStartTp", "loanPerMonthRates", "loanCustomPricesJson", "preferBookKey",
                          "lovePaymentType", "relation", "borrowStartTp", "borrowEndTp", "groupId"}},
        {"ICSavingRecordModel", {"modifyTp", "syncStatus", "status", "timestamp", "planName", "iconName",
                                 "iconColorHex", "iconStyle", "planType", "startTp", "endTp", "cycleType",
                                 "depositPrice", "currency", "continuousTime", "targetPrice", "savedPrice",
                                 "enableTransfer", "startPrice", "deltaPrice", "relatedJson", "clickjs",
                                 "isArchived"}},
        {"ICBudgetModel", {"modifyTp", "syncStatus", "status", "timestamp", "budgetType", "year", "month",
                           "yearForWeekOfYear", "weekOfYear", "budget", "isDefault", "mutipleBookPkey",
                           "categoryBudgets", "noCountCategory"}},
        {"ICMutipleBookModel", {"modifyTp", "syncStatus", "status", "timestamp", "type", "title", "iconName",
                                "iconColorHex", "customIconUrl", "iconStyle", "currency", "isDefault", "isArchived"}},
        {"ICRecordModel", {"modifyTp", "syncStatus", "status", "timestamp", "typeIconName", "typeIconTitle", "type",
                           "price", "typePkey", "remark", "mutipleBookPkey", "accountID", "fromAccountID",
                           "toAccountID", "claimStatusType", "claimId", "isCustomClaim", "realClaimPrice",
                           "refundPrice", "refundRelatedPkey", "transferType", "feePrice", "feeRelatedPkey",
                           "feeInAssetPkey", "discountPrice", "discountRelatedPkey", "discountInAssetPkey",
                           "autoAccountKey", "isAutoRecord", "isNoCountBudget", "isNotCountOutcome", "currency",
                           "rates", "images", "imageKeys", "totalInstallmentCount", "currentInstallmentIndex",
                           "installmentPKey", "originalInstallmentPKey", "isOriginInstallment", "isNotCountAsset",
                           "locationName", "locationInfo", "locationShortName", "tagKeys", "refundStatusType",
                           "refundRemark", "claimRemark", "assetUpdateType", "combinationFlag",
                           "combinationRelatedPkey", "extraPrice"}},
        {"PSRegularAccountingModel", {"modifyTp", "syncStatus", "status", "timestamp", "templateId", "name",
                                      "repeatType", "startTimestamp", "endTimestamp", "repeatDays", "symbol",
                                      "workingTp", "price", "accountID", "currency", "mutipleBookPkey", "typePkey",
                                      "remark", "typeIconTitle", "toAccountID", "typeIconName", "feePrice",
                                      "feeAccountID", "discountPrice", "discountAccountID", "isClaim", "isNoCount",
                                      "isNoBudge", "isArchived", "isPaused", "type", "recordType", "interval",
                                      "maxCount", "handledCount", "isInstallment", "installmentType",
                                      "totalInterest", "deductType", "remainderType", "roundType",
                                      "isInterestNotOccupy", "installmentFractionDigits", "quotaRecoveredAmount",
                                      "incluedInDebtType", "interestIncluedInDebtType", "installmentPrices",
                                      "interestPrices", "installmentStartTp", "installmentAccountId",
                                      "originRecordId", "originalInstallmentPkey", "tagKeys", "ungeneratedCount",
                                      "interestFractionDigits"}},
        {"ICTempleteModel", {"modifyTp", "syncStatus", "status", "timestamp", "type", "sourceType", "templateName",
                             "price", "typeIconName", "typeIconTitle", "typePkey", "remark", "currency",
                             "feePrice", "discountPrice", "mutipleBookPkey", "accountID", "fromAccountID",
                             "toAccountID", "recordArchivedString", "canClaim", "index", "isHidden"}},
    };
    auto it = allow.find(cls);
    if (it == allow.end()) die("WRITE_SCOPE_DENIED", "class cannot be created by tx: " + cls);
    return it->second;
}

void require_str_nonempty(const std::map<std::string, Val>& f, const char* name, const std::string& cls)
{
    auto it = f.find(name);
    if (it == f.end() || it->second.kind != VKind::STR || it->second.s.empty()) {
        die("INVALID_ARGUMENT", cls + "." + name + " must be a non-empty string");
    }
}

void require_int(const std::map<std::string, Val>& f, const char* name, int64_t expected, const std::string& cls)
{
    auto it = f.find(name);
    if (it == f.end() || it->second.kind != VKind::INT || it->second.i != expected) {
        die("INVALID_ARGUMENT", cls + "." + name + " must be " + std::to_string(expected));
    }
}

void require_bool_false(const std::map<std::string, Val>& f, const char* name, const std::string& cls)
{
    auto it = f.find(name);
    if (it == f.end() || it->second.kind != VKind::BOOL || it->second.b) {
        die("INVALID_ARGUMENT", cls + "." + name + " must be false");
    }
}

void require_positive_double(const std::map<std::string, Val>& f, const char* name, const std::string& cls)
{
    auto it = f.find(name);
    if (it == f.end() || it->second.kind != VKind::DOUBLE || it->second.d <= 0) {
        die("INVALID_ARGUMENT", cls + "." + name + " must be a positive double");
    }
}

void validate_create_invariants(const std::string& cls, const std::string& pk, const std::map<std::string, Val>& f)
{
    if (cls == "ICRecordTagModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "tag pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "title", "index", "groupId",
                                "colorhex", "isArchived"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required tag field: ") + req);
        }
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "status", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        require_bool_false(f, "isArchived", cls);
        require_str_nonempty(f, "title", cls);
        auto idx = f.at("index");
        if (idx.kind != VKind::INT || idx.i < 0) die("INVALID_ARGUMENT", "tag index must be a non-negative int");
        if (f.at("groupId").kind != VKind::NUL && f.at("groupId").kind != VKind::STR)
            die("INVALID_ARGUMENT", "tag groupId must be null or string");
        if (f.at("colorhex").kind != VKind::NUL) {
            if (f.at("colorhex").kind != VKind::STR || !is_hex_color(f.at("colorhex").s))
                die("INVALID_ARGUMENT", "tag colorhex must be null or #RRGGBB/#AARRGGBB");
        }
    }
    else if (cls == "ICRecordTagGroupModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "tag group pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "title", "index", "isArchived"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required tag group field: ") + req);
        }
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "status", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        auto ts = f.at("timestamp");
        if (ts.kind != VKind::DOUBLE || ts.d != 0.0) die("INVALID_ARGUMENT", "tag group timestamp must be 0");
        require_bool_false(f, "isArchived", cls);
        require_str_nonempty(f, "title", cls);
        auto idx = f.at("index");
        if (idx.kind != VKind::INT || idx.i < 0) die("INVALID_ARGUMENT", "tag group index must be a non-negative int");
    }
    else if (cls == "ICRecordTypeModelV2") {
        if (pk.empty() || pk.size() > 512) die("INVALID_ARGUMENT", "category pKey is invalid");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "index", "type", "title",
                                "imageName", "bookId", "iconColorHex", "iconStyle", "customIconUrl", "level",
                                "releatedTypePkey", "isDefault", "isDeleted", "isArchived"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required category field: ") + req);
        }
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "status", 0, cls);
        require_int(f, "isDefault", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        require_bool_false(f, "isDeleted", cls);
        require_bool_false(f, "isArchived", cls);
        require_str_nonempty(f, "title", cls);
        require_str_nonempty(f, "imageName", cls);
        require_str_nonempty(f, "bookId", cls);
        if (f.at("type").kind != VKind::INT || (f.at("type").i != 0 && f.at("type").i != 1))
            die("INVALID_ARGUMENT", "category type must be 0 or 1");
        if (f.at("iconStyle").kind != VKind::INT || (f.at("iconStyle").i != 0 && f.at("iconStyle").i != 3))
            die("INVALID_ARGUMENT", "category iconStyle must be 0 or 3");
        if (f.at("level").kind != VKind::INT || (f.at("level").i != 0 && f.at("level").i != 1))
            die("INVALID_ARGUMENT", "category level must be 0 or 1");
        auto idx = f.at("index");
        if (idx.kind != VKind::INT || idx.i < 0) die("INVALID_ARGUMENT", "category index must be a non-negative int");
        if (f.at("iconColorHex").kind != VKind::NUL &&
            (f.at("iconColorHex").kind != VKind::STR || !is_hex_color(f.at("iconColorHex").s)))
            die("INVALID_ARGUMENT", "category iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        if (f.at("level").i == 0) {
            if (f.at("releatedTypePkey").kind != VKind::NUL)
                die("INVALID_ARGUMENT", "top-level category must have null parent");
        }
        else if (f.at("releatedTypePkey").kind != VKind::STR || f.at("releatedTypePkey").s.empty()) {
            die("INVALID_ARGUMENT", "child category must have a parent pKey");
        }
    }
    else if (cls == "ICAssetModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "account pKey must be an uppercase UUID");
        for (const char* req : {"accountName", "modifyTp", "syncStatus", "status", "timestamp", "depositType",
                                "accountType", "price", "classifyName", "remark", "iconColorHex", "currency",
                                "isHidden", "isArchieve", "preferBookKey", "groupId", "borrowStartTp", "borrowEndTp",
                                "lovePaymentType", "relation", "noInterestDateNumber", "isNoCount", "isHiddenCount",
                                "noUsedToRecord", "shouldAlarm", "alarmTime", "extraDays", "isCountBillDate",
                                "loanType", "loanCount", "loanHandledCount", "loanStartTp", "debtLimit"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required asset field: ") + req);
        }
        require_int(f, "status", 1, cls);
        require_int(f, "syncStatus", 0, cls);
        require_bool_false(f, "isHidden", cls);
        require_bool_false(f, "isArchieve", cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "borrowStartTp", cls);
        auto name = f.at("accountName");
        if (name.kind != VKind::STR || name.s.empty() || name.s.size() > 300)
            die("INVALID_ARGUMENT", "accountName must be a non-empty string up to 300 bytes");
        auto cur = f.at("currency");
        if (cur.kind != VKind::STR || cur.s.size() != 3) die("INVALID_ARGUMENT", "currency must be a 3-letter code");
        auto price = f.at("price");
        if (price.kind != VKind::STR || !is_strict_decimal(price.s))
            die("INVALID_ARGUMENT", "price must be a strict decimal string");
        auto cls_name = f.at("classifyName");
        if (cls_name.kind != VKind::STR || cls_name.s.empty()) die("INVALID_ARGUMENT", "classifyName must be non-empty");
        if (f.at("iconColorHex").kind != VKind::NUL &&
            (f.at("iconColorHex").kind != VKind::STR || !is_hex_color(f.at("iconColorHex").s)))
            die("INVALID_ARGUMENT", "iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        if (f.at("groupId").kind != VKind::NUL &&
            (f.at("groupId").kind != VKind::STR || f.at("groupId").s.empty()))
            die("INVALID_ARGUMENT", "groupId must be null or non-empty string");
        auto at = f.at("accountType");
        if (at.kind != VKind::INT || at.i < 0 || at.i > 4) die("INVALID_ARGUMENT", "accountType must be 0..4");
        if (f.at("depositType").kind != VKind::INT || (f.at("depositType").i != 0 && f.at("depositType").i != 1))
            die("INVALID_ARGUMENT", "depositType must be 0 or 1");
        auto ts = f.at("timestamp");
        if (ts.kind != VKind::DOUBLE || ts.d < 0) die("INVALID_ARGUMENT", "timestamp must be >= 0");
    }
    else if (cls == "ICSavingRecordModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "saving plan pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "planName", "iconName",
                                "iconColorHex", "iconStyle", "planType", "startTp", "endTp", "cycleType",
                                "depositPrice", "currency", "continuousTime", "targetPrice", "savedPrice",
                                "enableTransfer", "startPrice", "deltaPrice", "relatedJson", "clickjs",
                                "isArchived"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required saving field: ") + req);
        }
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "status", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        require_bool_false(f, "isArchived", cls);
        require_str_nonempty(f, "planName", cls);
        require_str_nonempty(f, "iconName", cls);
        auto cur = f.at("currency");
        if (cur.kind != VKind::STR || cur.s.size() != 3) die("INVALID_ARGUMENT", "saving currency must be a 3-letter code");
        auto pt = f.at("planType");
        if (pt.kind != VKind::INT || pt.i < 0 || pt.i > 3) die("INVALID_ARGUMENT", "saving planType must be 0..3");
        auto ct = f.at("cycleType");
        if (ct.kind != VKind::INT || ct.i < 0 || ct.i > 3) die("INVALID_ARGUMENT", "saving cycleType must be 0..3");
        auto istyle = f.at("iconStyle");
        if (istyle.kind != VKind::INT || (istyle.i != 0 && istyle.i != 3))
            die("INVALID_ARGUMENT", "saving iconStyle must be 0 or 3");
        if (f.at("iconColorHex").kind != VKind::NUL &&
            (f.at("iconColorHex").kind != VKind::STR || !is_hex_color(f.at("iconColorHex").s)))
            die("INVALID_ARGUMENT", "saving iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        if (f.at("startTp").kind != VKind::DOUBLE || f.at("endTp").kind != VKind::DOUBLE ||
            f.at("startTp").d <= 0 || f.at("endTp").d < f.at("startTp").d)
            die("INVALID_ARGUMENT", "saving startTp/endTp must be positive with endTp >= startTp");
    }
    else if (cls == "ICBudgetModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "budget pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "budgetType", "year", "month",
                                "yearForWeekOfYear", "weekOfYear", "isDefault"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required budget field: ") + req);
        }
        require_int(f, "status", 1, cls);
        require_int(f, "syncStatus", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        auto bt = f.at("budgetType");
        if (bt.kind != VKind::INT || (bt.i != 0 && bt.i != 1 && bt.i != 2))
            die("INVALID_ARGUMENT", "budgetType must be 0 (month), 1 (year), or 2 (week)");
        auto yr = f.at("year");
        auto mo = f.at("month");
        auto yw = f.at("yearForWeekOfYear");
        auto wy = f.at("weekOfYear");
        if (yr.kind != VKind::INT || yr.i < 2000 || yr.i > 2100) die("INVALID_ARGUMENT", "budget year must be 2000..2100");
        if (mo.kind != VKind::INT || mo.i < 1 || mo.i > 12) die("INVALID_ARGUMENT", "budget month must be 1..12");
        if (yw.kind != VKind::INT || yw.i < 0 || yw.i > 2100) die("INVALID_ARGUMENT", "budget yearForWeekOfYear invalid");
        if (wy.kind != VKind::INT || wy.i < 0 || wy.i > 53) die("INVALID_ARGUMENT", "budget weekOfYear must be 0..53");
        if (f.at("isDefault").kind != VKind::BOOL) die("INVALID_ARGUMENT", "budget isDefault must be bool");
        if (f.count("budget") && f.at("budget").kind != VKind::NUL) {
            if (f.at("budget").kind != VKind::STR ||
                (!f.at("budget").s.empty() && (!is_strict_decimal(f.at("budget").s) || f.at("budget").s[0] == '-')))
                die("INVALID_ARGUMENT", "budget must be null, empty, or a non-negative strict decimal string");
        }
    }
    else if (cls == "ICMutipleBookModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "book pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "type", "title",
                                "iconName", "iconStyle", "isDefault", "isArchived"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required book field: ") + req);
        }
        require_int(f, "status", 0, cls);
        require_int(f, "syncStatus", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        require_bool_false(f, "isDefault", cls);
        require_bool_false(f, "isArchived", cls);
        auto bt = f.at("type");
        if (bt.kind != VKind::INT || (bt.i != 0 && bt.i != 8))
            die("INVALID_ARGUMENT", "book type must be 0 or 8");
        auto title = f.at("title");
        if (title.kind != VKind::STR || title.s.empty() || title.s.size() > 300)
            die("INVALID_ARGUMENT", "book title must be 1..300 bytes");
        require_str_nonempty(f, "iconName", cls);
        auto istyle = f.at("iconStyle");
        if (istyle.kind != VKind::INT || (istyle.i != 0 && istyle.i != 3))
            die("INVALID_ARGUMENT", "book iconStyle must be 0 or 3");
        if (f.count("iconColorHex") && f.at("iconColorHex").kind != VKind::NUL &&
            (f.at("iconColorHex").kind != VKind::STR || !is_hex_color(f.at("iconColorHex").s)))
            die("INVALID_ARGUMENT", "book iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        if (f.count("currency") && f.at("currency").kind != VKind::NUL &&
            (f.at("currency").kind != VKind::STR || f.at("currency").s.size() != 3))
            die("INVALID_ARGUMENT", "book currency must be null or a 3-letter code");
    }
    else if (cls == "ICRecordModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "record pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "type", "price",
                                "transferType", "currency", "rates", "typeIconName", "typeIconTitle",
                                "assetUpdateType", "combinationFlag", "claimStatusType", "refundStatusType",
                                "isAutoRecord", "isOriginInstallment", "totalInstallmentCount",
                                "currentInstallmentIndex"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required record field: ") + req);
        }
        auto t_val = f.at("type");
        auto cst_val = f.at("claimStatusType");
        auto tt_val = f.at("transferType");
        if (t_val.kind != VKind::INT || cst_val.kind != VKind::INT || tt_val.kind != VKind::INT)
            die("INVALID_ARGUMENT", "ICRecordModel type, claimStatusType and transferType must be int");
        int64_t rtype = t_val.i;
        int64_t cst = cst_val.i;
        int64_t tt = tt_val.i;
        if (tt != 0 && !(rtype == 3 && cst == 0 && (tt == 1 || tt == 6)))
            die("INVALID_ARGUMENT", "ICRecordModel.transferType must be 0 (or 1 for fee / 6 for installment creation)");
        auto st_val = f.at("status");
        auto cf_val = f.at("combinationFlag");
        if (st_val.kind != VKind::INT || cf_val.kind != VKind::INT)
            die("INVALID_ARGUMENT", "ICRecordModel status and combinationFlag must be int");
        bool is_combo_main = (cf_val.i == 1 && (rtype == 0 || rtype == 1) && cst == 0 && tt == 0);
        bool is_combo_child = (cf_val.i == 0 && (rtype == 0 || rtype == 1) && cst == 0 && tt == 0 &&
                               f.count("combinationRelatedPkey") &&
                               f.at("combinationRelatedPkey").kind == VKind::STR &&
                               !f.at("combinationRelatedPkey").s.empty());
        bool is_inst_creation = (rtype == 3 && cst == 0 && tt == 6);
        if (is_combo_child) {
            if (st_val.i != 0 && st_val.i != 1)
                die("INVALID_ARGUMENT", "combination child status must be 0 or 1");
        }
        else {
            require_int(f, "status", 1, cls);
            if (!is_combo_main) require_int(f, "combinationFlag", 0, cls);
        }
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "assetUpdateType", 0, cls);
        require_int(f, "refundStatusType", 0, cls);
        if (!is_inst_creation) {
            require_int(f, "totalInstallmentCount", 0, cls);
        }
        require_int(f, "currentInstallmentIndex", 0, cls);
        require_bool_false(f, "isAutoRecord", cls);
        require_bool_false(f, "isOriginInstallment", cls);
        require_positive_double(f, "modifyTp", cls);
        auto ts_it = f.find("timestamp");
        if (ts_it == f.end() || ts_it->second.kind != VKind::DOUBLE || !std::isfinite(ts_it->second.d))
            die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a finite double");
        auto price = f.at("price");
        if (price.kind != VKind::STR || !is_strict_decimal(price.s) || price.s[0] == '-' ||
            std::strtod(price.s.c_str(), nullptr) <= 0.0)
            die("INVALID_ARGUMENT", "ICRecordModel.price must be a positive strict decimal string");
        auto cur = f.at("currency");
        if (cur.kind != VKind::STR || cur.s.size() != 3) die("INVALID_ARGUMENT", "currency must be a 3-letter code");
        if (!is_inst_creation) {
            require_str_nonempty(f, "rates", cls);
        }
        else if (f.at("rates").kind != VKind::NUL && f.at("rates").kind != VKind::STR) {
            die("INVALID_ARGUMENT", "installment creation rates must be null or string");
        }

        if (is_combo_main) {
            if (f.count("accountID") && f.at("accountID").kind != VKind::NUL &&
                (f.at("accountID").kind != VKind::STR || !f.at("accountID").s.empty()))
                die("INVALID_ARGUMENT", "combination main record accountID must be null or empty");
            if (!f.count("combinationRelatedPkey") || f.at("combinationRelatedPkey").kind != VKind::STR ||
                f.at("combinationRelatedPkey").s.empty())
                die("INVALID_ARGUMENT", "combination main record requires combinationRelatedPkey");
            const std::string& rel = f.at("combinationRelatedPkey").s;
            size_t count = 0, pos_c = 0;
            while (pos_c <= rel.size()) {
                size_t comma = rel.find(',', pos_c);
                std::string tok = (comma == std::string::npos) ? rel.substr(pos_c) : rel.substr(pos_c, comma - pos_c);
                if (!is_upper_uuid(tok))
                    die("INVALID_ARGUMENT", "combination main combinationRelatedPkey must contain comma-joined uppercase UUIDs");
                ++count;
                if (comma == std::string::npos) break;
                pos_c = comma + 1;
            }
            if (count < 2)
                die("INVALID_ARGUMENT", "combination main record requires at least 2 split child UUIDs");
            require_str_nonempty(f, "typeIconName", cls);
            require_str_nonempty(f, "typeIconTitle", cls);
            if (!f.count("typePkey") || f.at("typePkey").kind != VKind::STR || f.at("typePkey").s.empty())
                die("INVALID_ARGUMENT", "combination main record requires typePkey");
            if (ts_it->second.d <= 0) die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a positive double");
        }
        else if (is_combo_child) {
            require_str_nonempty(f, "accountID", cls);
            if (!is_upper_uuid(f.at("combinationRelatedPkey").s))
                die("INVALID_ARGUMENT", "combination child combinationRelatedPkey must be parent uppercase UUID");
            require_str_nonempty(f, "typeIconName", cls);
            require_str_nonempty(f, "typeIconTitle", cls);
            if (!f.count("typePkey") || f.at("typePkey").kind != VKind::STR || f.at("typePkey").s.empty())
                die("INVALID_ARGUMENT", "combination child record requires typePkey");
            if (ts_it->second.d <= 0) die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a positive double");
        }
        else if (is_inst_creation) {
            require_str_nonempty(f, "fromAccountID", cls);
            if (!is_upper_uuid(f.at("fromAccountID").s))
                die("INVALID_ARGUMENT", "installment creation fromAccountID must be an uppercase UUID");
            if (f.count("accountID") && f.at("accountID").kind != VKind::NUL &&
                (f.at("accountID").kind != VKind::STR || !f.at("accountID").s.empty()))
                die("INVALID_ARGUMENT", "installment creation accountID must be null or empty");
            if (f.count("toAccountID") && f.at("toAccountID").kind != VKind::NUL &&
                (f.at("toAccountID").kind != VKind::STR || !f.at("toAccountID").s.empty()))
                die("INVALID_ARGUMENT", "installment creation toAccountID must be null or empty");
            if (f.count("typePkey") && f.at("typePkey").kind != VKind::NUL)
                die("INVALID_ARGUMENT", "installment creation typePkey must be null");
            if (f.at("typeIconTitle").kind != VKind::STR || f.at("typeIconTitle").s != "分期创建" ||
                f.at("typeIconName").kind != VKind::STR || f.at("typeIconName").s != "分期创建")
                die("INVALID_ARGUMENT", "installment creation requires typeIconTitle/typeIconName='分期创建'");
            auto tc = f.at("totalInstallmentCount");
            if (tc.kind != VKind::INT || tc.i < 1 || tc.i > 480)
                die("INVALID_ARGUMENT", "installment creation totalInstallmentCount must be 1..480");
            if (!f.count("installmentPKey") || f.at("installmentPKey").kind != VKind::STR ||
                !is_upper_uuid(f.at("installmentPKey").s))
                die("INVALID_ARGUMENT", "installment creation installmentPKey must be an uppercase UUID");
            if (!f.count("originalInstallmentPKey") || f.at("originalInstallmentPKey").kind != VKind::STR ||
                !is_upper_uuid(f.at("originalInstallmentPKey").s))
                die("INVALID_ARGUMENT", "installment creation originalInstallmentPKey must be an uppercase UUID");
            if (ts_it->second.d <= 0) die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a positive double");
        }
        else if (rtype == 3 && cst == 0 && tt == 0) {
            if (!f.count("fromAccountID") || !f.count("toAccountID"))
                die("INVALID_ARGUMENT", "transfer requires fromAccountID and toAccountID");
            require_str_nonempty(f, "fromAccountID", cls);
            require_str_nonempty(f, "toAccountID", cls);
            if (f.at("fromAccountID").s == f.at("toAccountID").s)
                die("INVALID_ARGUMENT", "transfer fromAccountID and toAccountID must differ");
            if (f.count("accountID") && f.at("accountID").kind != VKind::NUL &&
                (f.at("accountID").kind != VKind::STR || !f.at("accountID").s.empty()))
                die("INVALID_ARGUMENT", "transfer accountID must be null or empty");
            if (ts_it->second.d <= 0) die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a positive double");
        }
        else if (rtype == 3 && cst == 0 && tt == 1) {
            require_str_nonempty(f, "accountID", cls);
            if (f.count("fromAccountID") && f.at("fromAccountID").kind != VKind::NUL &&
                (f.at("fromAccountID").kind != VKind::STR || !f.at("fromAccountID").s.empty()))
                die("INVALID_ARGUMENT", "fee companion fromAccountID must be null or empty");
            if (f.count("toAccountID") && f.at("toAccountID").kind != VKind::NUL &&
                (f.at("toAccountID").kind != VKind::STR || !f.at("toAccountID").s.empty()))
                die("INVALID_ARGUMENT", "fee companion toAccountID must be null or empty");
            if (f.at("typeIconTitle").kind != VKind::STR || f.at("typeIconTitle").s != "转账手续费" ||
                f.at("typeIconName").kind != VKind::STR || f.at("typeIconName").s != "转账")
                die("INVALID_ARGUMENT", "fee companion requires typeIconTitle='转账手续费', typeIconName='转账'");
            if (ts_it->second.d <= 0) die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a positive double");
        }
        else if (rtype == 5 && cst == 0 && tt == 0) {
            require_str_nonempty(f, "accountID", cls);
            auto rk = f.find("refundRelatedPkey");
            if (rk == f.end() || rk->second.kind != VKind::STR || !is_upper_uuid(rk->second.s))
                die("INVALID_ARGUMENT", "refund record refundRelatedPkey must be an uppercase UUID");
            if (f.count("refundPrice") && f.at("refundPrice").kind != VKind::NUL)
                die("INVALID_ARGUMENT", "refund record refundPrice must be null");
            if (f.count("claimId") && f.at("claimId").kind != VKind::NUL)
                die("INVALID_ARGUMENT", "refund record claimId must be null");
            if (f.at("typeIconTitle").kind != VKind::STR || f.at("typeIconTitle").s != "退款入账" ||
                f.at("typeIconName").kind != VKind::STR || f.at("typeIconName").s != "退款")
                die("INVALID_ARGUMENT", "refund record requires typeIconTitle='退款入账', typeIconName='退款'");
            if (ts_it->second.d <= 0) die("INVALID_ARGUMENT", "ICRecordModel.timestamp must be a positive double");
        }
        else if ((rtype == 4 && (cst == 0 || cst == 2 || cst == 4)) || (rtype == 0 && cst == 3)) {
            auto cid = f.find("claimId");
            if (cid == f.end() || cid->second.kind != VKind::STR || !is_upper_uuid(cid->second.s))
                die("INVALID_ARGUMENT", "reimbursement record claimId must be an uppercase UUID");
            require_bool_false(f, "isCustomClaim", cls);
            if (cst == 0) {
                if (f.count("realClaimPrice") && f.at("realClaimPrice").kind != VKind::NUL)
                    die("INVALID_ARGUMENT", "pending reimbursement realClaimPrice must be null");
                require_str_nonempty(f, "typeIconName", cls);
                require_str_nonempty(f, "typeIconTitle", cls);
                if (!f.count("typePkey") || f.at("typePkey").kind != VKind::STR || f.at("typePkey").s.empty())
                    die("INVALID_ARGUMENT", "pending reimbursement requires typePkey");
            }
            else if (cst == 2) {
                if (f.count("accountID") && f.at("accountID").kind != VKind::NUL)
                    die("INVALID_ARGUMENT", "reimbursement receipt accountID must be null");
                require_str_nonempty(f, "toAccountID", cls);
                if (f.at("typeIconTitle").kind != VKind::STR || f.at("typeIconTitle").s != "报销入账" ||
                    f.at("typeIconName").kind != VKind::STR || f.at("typeIconName").s != "报销入账")
                    die("INVALID_ARGUMENT", "reimbursement receipt requires typeIconTitle/typeIconName='报销入账'");
                if (f.count("typePkey") && f.at("typePkey").kind != VKind::NUL)
                    die("INVALID_ARGUMENT", "reimbursement receipt typePkey must be null");
            }
            else if (cst == 3) {
                require_str_nonempty(f, "typeIconName", cls);
                require_str_nonempty(f, "typeIconTitle", cls);
            }
            else if (cst == 4) {
                require_str_nonempty(f, "accountID", cls);
                if (f.at("typeIconTitle").kind != VKind::STR || f.at("typeIconTitle").s != "报销收入" ||
                    f.at("typeIconName").kind != VKind::STR || f.at("typeIconName").s != "报销")
                    die("INVALID_ARGUMENT", "reimbursement excess requires typeIconTitle='报销收入', typeIconName='报销'");
                if (f.count("typePkey") && f.at("typePkey").kind != VKind::NUL)
                    die("INVALID_ARGUMENT", "reimbursement excess typePkey must be null");
            }
        }
        else {
            die("INVALID_ARGUMENT", "ICRecordModel tx create is limited to type=3 transfers/fees, type=5 refunds, reimbursements, and combinations");
        }
    }
    else if (cls == "PSRegularAccountingModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "regular plan pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "name", "repeatType",
                                "startTimestamp", "endTimestamp", "workingTp", "price", "currency",
                                "isInstallment", "type", "recordType", "interval", "maxCount", "handledCount"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required regular plan field: ") + req);
        }
        require_int(f, "status", 0, cls);
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "recordType", 0, cls);
        if (f.at("isInstallment").kind != VKind::BOOL)
            die("INVALID_ARGUMENT", "PSRegularAccountingModel.isInstallment must be bool");
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        require_positive_double(f, "startTimestamp", cls);
        require_positive_double(f, "endTimestamp", cls);
        require_positive_double(f, "workingTp", cls);
        if (f.at("endTimestamp").d < f.at("startTimestamp").d)
            die("INVALID_ARGUMENT", "PSRegularAccountingModel endTimestamp must be >= startTimestamp");
        require_str_nonempty(f, "name", cls);
        auto cur = f.at("currency");
        if (cur.kind != VKind::STR || cur.s.size() != 3) die("INVALID_ARGUMENT", "regular plan currency must be a 3-letter code");
        auto price = f.at("price");
        if (price.kind != VKind::STR || !is_strict_decimal(price.s) || price.s[0] == '-' ||
            std::strtod(price.s.c_str(), nullptr) <= 0.0)
            die("INVALID_ARGUMENT", "PSRegularAccountingModel.price must be a positive strict decimal");
        if (!f.at("isInstallment").b) {
            require_int(f, "handledCount", 0, cls);
            auto rt = f.at("type");
            if (rt.kind != VKind::INT || (rt.i != 0 && rt.i != 1 && rt.i != 3))
                die("INVALID_ARGUMENT", "PSRegularAccountingModel.type must be 0, 1, or 3");
            auto rep = f.at("repeatType");
            if (rep.kind != VKind::INT || rep.i < 0 || rep.i > 2)
                die("INVALID_ARGUMENT", "PSRegularAccountingModel.repeatType must be 0 (daily), 1 (weekly), or 2 (monthly)");
            auto iv = f.at("interval");
            if (iv.kind != VKind::INT || iv.i < 1)
                die("INVALID_ARGUMENT", "PSRegularAccountingModel.interval must be >= 1");
            auto mc = f.at("maxCount");
            if (mc.kind != VKind::INT || mc.i < 0)
                die("INVALID_ARGUMENT", "PSRegularAccountingModel.maxCount must be >= 0");
        }
        else {
            for (const char* req : {"installmentType", "deductType", "remainderType", "roundType",
                                    "incluedInDebtType", "interestIncluedInDebtType",
                                    "installmentPrices", "installmentStartTp", "installmentAccountId",
                                    "originalInstallmentPkey", "ungeneratedCount"}) {
                if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required installment field: ") + req);
            }
            require_int(f, "type", 0, cls);
            require_int(f, "installmentType", 0, cls);
            require_int(f, "repeatType", 2, cls);
            require_int(f, "interval", 0, cls);
            require_positive_double(f, "installmentStartTp", cls);
            auto mc = f.at("maxCount");
            auto hc = f.at("handledCount");
            auto ug = f.at("ungeneratedCount");
            if (mc.kind != VKind::INT || mc.i < 1 || mc.i > 480)
                die("INVALID_ARGUMENT", "installment maxCount must be 1..480");
            if (hc.kind != VKind::INT || hc.i < 0 || hc.i >= mc.i)
                die("INVALID_ARGUMENT", "installment handledCount must be 0..maxCount-1");
            if (ug.kind != VKind::INT || ug.i != hc.i)
                die("INVALID_ARGUMENT", "installment ungeneratedCount must equal handledCount");
            if (f.at("deductType").kind != VKind::INT || f.at("deductType").i < 0 || f.at("deductType").i > 2)
                die("INVALID_ARGUMENT", "installment deductType must be 0..2");
            if (f.at("remainderType").kind != VKind::INT || f.at("remainderType").i < 0 || f.at("remainderType").i > 1)
                die("INVALID_ARGUMENT", "installment remainderType must be 0..1");
            if (f.at("roundType").kind != VKind::INT || f.at("roundType").i < 0 || f.at("roundType").i > 2)
                die("INVALID_ARGUMENT", "installment roundType must be 0..2");
            if (f.at("incluedInDebtType").kind != VKind::INT || f.at("incluedInDebtType").i < 0 || f.at("incluedInDebtType").i > 1)
                die("INVALID_ARGUMENT", "installment incluedInDebtType must be 0..1");
            if (f.at("interestIncluedInDebtType").kind != VKind::INT || f.at("interestIncluedInDebtType").i < 0 || f.at("interestIncluedInDebtType").i > 1)
                die("INVALID_ARGUMENT", "installment interestIncluedInDebtType must be 0..1");
            if (f.at("installmentAccountId").kind != VKind::STR || !is_upper_uuid(f.at("installmentAccountId").s))
                die("INVALID_ARGUMENT", "installmentAccountId must be an uppercase UUID");
            if (f.at("originalInstallmentPkey").kind != VKind::STR || !is_upper_uuid(f.at("originalInstallmentPkey").s))
                die("INVALID_ARGUMENT", "originalInstallmentPkey must be an uppercase UUID");
            require_str_nonempty(f, "installmentPrices", cls);
            if (f.count("totalInterest") && f.at("totalInterest").kind != VKind::NUL) {
                if (f.at("totalInterest").kind != VKind::STR || !is_strict_decimal(f.at("totalInterest").s) ||
                    f.at("totalInterest").s[0] == '-')
                    die("INVALID_ARGUMENT", "installment totalInterest must be null or non-negative strict decimal");
            }
            if (f.count("interestPrices") && f.at("interestPrices").kind != VKind::NUL &&
                (f.at("interestPrices").kind != VKind::STR || f.at("interestPrices").s.empty()))
                die("INVALID_ARGUMENT", "installment interestPrices must be null or non-empty string");
            if (f.count("quotaRecoveredAmount") && f.at("quotaRecoveredAmount").kind != VKind::NUL) {
                if (f.at("quotaRecoveredAmount").kind != VKind::STR || !is_strict_decimal(f.at("quotaRecoveredAmount").s) ||
                    f.at("quotaRecoveredAmount").s[0] == '-')
                    die("INVALID_ARGUMENT", "installment quotaRecoveredAmount must be null or non-negative strict decimal");
            }
        }
    }
    else if (cls == "ICTempleteModel") {
        if (!is_upper_uuid(pk)) die("INVALID_ARGUMENT", "template pKey must be an uppercase UUID");
        for (const char* req : {"modifyTp", "syncStatus", "status", "timestamp", "type", "sourceType",
                                "templateName", "currency", "index", "isHidden", "canClaim"}) {
            if (!f.count(req)) die("INVALID_ARGUMENT", std::string("missing required template field: ") + req);
        }
        require_int(f, "status", 0, cls);
        require_int(f, "syncStatus", 0, cls);
        require_int(f, "sourceType", 0, cls);
        require_positive_double(f, "modifyTp", cls);
        require_positive_double(f, "timestamp", cls);
        require_str_nonempty(f, "templateName", cls);
        auto tt = f.at("type");
        if (tt.kind != VKind::INT || (tt.i != 0 && tt.i != 1 && tt.i != 3))
            die("INVALID_ARGUMENT", "ICTempleteModel.type must be 0, 1, or 3");
        auto cur = f.at("currency");
        if (cur.kind != VKind::STR || cur.s.size() != 3) die("INVALID_ARGUMENT", "template currency must be a 3-letter code");
        auto idx = f.at("index");
        if (idx.kind != VKind::INT || idx.i < 0)
            die("INVALID_ARGUMENT", "ICTempleteModel.index must be >= 0");
        if (f.count("price") && f.at("price").kind != VKind::NUL) {
            if (f.at("price").kind != VKind::STR ||
                (!f.at("price").s.empty() && (!is_strict_decimal(f.at("price").s) || f.at("price").s[0] == '-')))
                die("INVALID_ARGUMENT", "ICTempleteModel.price must be null, empty, or non-negative strict decimal");
        }
    }
    else {
        die("WRITE_SCOPE_DENIED", "class cannot be created by tx: " + cls);
    }
}

void validate_update_invariants(const std::string& cls, const std::map<std::string, Val>& f)
{
    if (cls == "ICRecordModel") {
        auto tk = f.find("tagKeys");
        if (tk != f.end()) {
            if (tk->second.kind != VKind::NUL && tk->second.kind != VKind::STR)
                die("INVALID_ARGUMENT", "tagKeys must be null or string");
            if (tk->second.kind == VKind::STR && !valid_tag_keys(tk->second.s))
                die("INVALID_ARGUMENT", "tagKeys must be empty or '#'-joined uppercase pKeys with no empty tokens");
        }
        auto loc = f.find("locationInfo");
        if (loc != f.end() && loc->second.kind != VKind::NUL) {
            if (loc->second.kind != VKind::STR || !valid_location_info(loc->second.s))
                die("INVALID_ARGUMENT", "locationInfo must be null or 'latitude,longitude' in range");
        }
        for (const char* df : {"discountPrice", "refundPrice", "feePrice"}) {
            auto it = f.find(df);
            if (it != f.end() && it->second.kind != VKind::NUL) {
                if (it->second.kind != VKind::STR ||
                    (!it->second.s.empty() && (!is_strict_decimal(it->second.s) || it->second.s[0] == '-')))
                    die("INVALID_ARGUMENT", std::string(df) + " must be null, empty, or a non-negative strict decimal");
            }
        }
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
    else if (cls == "ICRecordTagModel") {
        if (f.count("status")) die("WRITE_SCOPE_DENIED", "tag status is immutable for tx update");
        auto title = f.find("title");
        if (title != f.end() && (title->second.kind != VKind::STR || title->second.s.empty()))
            die("INVALID_ARGUMENT", "tag title must be non-empty");
        auto idx = f.find("index");
        if (idx != f.end() && (idx->second.kind != VKind::INT || idx->second.i < 0))
            die("INVALID_ARGUMENT", "tag index must be a non-negative int");
        auto gid = f.find("groupId");
        if (gid != f.end() && gid->second.kind != VKind::NUL &&
            (gid->second.kind != VKind::STR || gid->second.s.empty()))
            die("INVALID_ARGUMENT", "tag groupId must be null or non-empty string");
        auto col = f.find("colorhex");
        if (col != f.end() && col->second.kind != VKind::NUL &&
            (col->second.kind != VKind::STR || !is_hex_color(col->second.s)))
            die("INVALID_ARGUMENT", "tag colorhex must be null or #RRGGBB/#AARRGGBB");
    }
    else if (cls == "ICRecordTagGroupModel") {
        if (f.count("status")) die("WRITE_SCOPE_DENIED", "tag group status is immutable for tx update");
        auto title = f.find("title");
        if (title != f.end() && (title->second.kind != VKind::STR || title->second.s.empty()))
            die("INVALID_ARGUMENT", "tag group title must be non-empty");
        auto idx = f.find("index");
        if (idx != f.end() && (idx->second.kind != VKind::INT || idx->second.i < 0))
            die("INVALID_ARGUMENT", "tag group index must be a non-negative int");
    }
    else if (cls == "ICRecordTypeModelV2") {
        for (const char* immutable : {"status", "timestamp", "type", "level", "releatedTypePkey", "isDefault", "bookId"}) {
            if (f.count(immutable)) die("WRITE_SCOPE_DENIED", std::string("category field is immutable for tx update: ") + immutable);
        }
        auto title = f.find("title");
        if (title != f.end() && (title->second.kind != VKind::STR || title->second.s.empty()))
            die("INVALID_ARGUMENT", "category title must be non-empty");
        auto img = f.find("imageName");
        if (img != f.end() && (img->second.kind != VKind::STR || img->second.s.empty()))
            die("INVALID_ARGUMENT", "category imageName must be non-empty");
        auto style = f.find("iconStyle");
        if (style != f.end() && (style->second.kind != VKind::INT || (style->second.i != 0 && style->second.i != 3)))
            die("INVALID_ARGUMENT", "category iconStyle must be 0 or 3");
        auto col = f.find("iconColorHex");
        if (col != f.end() && col->second.kind != VKind::NUL &&
            (col->second.kind != VKind::STR || !is_hex_color(col->second.s)))
            die("INVALID_ARGUMENT", "category iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        auto url = f.find("customIconUrl");
        if (url != f.end() && url->second.kind != VKind::NUL && url->second.kind != VKind::STR)
            die("INVALID_ARGUMENT", "category customIconUrl must be null or string");
    }
    else if (cls == "ICAssetModel") {
        auto cn = f.find("classifyName");
        if (cn != f.end() && (cn->second.kind != VKind::STR || cn->second.s.empty()))
            die("INVALID_ARGUMENT", "asset classifyName must be non-empty");
        auto an = f.find("accountName");
        if (an != f.end() && (an->second.kind != VKind::STR || an->second.s.empty() || an->second.s.size() > 300))
            die("INVALID_ARGUMENT", "asset accountName must be a non-empty string up to 300 bytes");
        auto col = f.find("iconColorHex");
        if (col != f.end() && col->second.kind != VKind::NUL &&
            (col->second.kind != VKind::STR || !is_hex_color(col->second.s)))
            die("INVALID_ARGUMENT", "asset iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        auto gid = f.find("groupId");
        if (gid != f.end() && gid->second.kind != VKind::NUL &&
            (gid->second.kind != VKind::STR || gid->second.s.empty()))
            die("INVALID_ARGUMENT", "asset groupId must be null or non-empty string");
        auto pr = f.find("price");
        if (pr != f.end() && (pr->second.kind != VKind::STR || !is_strict_decimal(pr->second.s)))
            die("INVALID_ARGUMENT", "asset price must be a strict decimal string");
        auto ip = f.find("installmentPrice");
        if (ip != f.end() && ip->second.kind != VKind::NUL) {
            if (ip->second.kind != VKind::STR ||
                (!ip->second.s.empty() && (!is_strict_decimal(ip->second.s) || ip->second.s[0] == '-')))
                die("INVALID_ARGUMENT", "asset installmentPrice must be null, empty, or a non-negative strict decimal string");
        }
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "asset status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "asset soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
    else if (cls == "ICSavingRecordModel") {
        auto pn = f.find("planName");
        if (pn != f.end() && (pn->second.kind != VKind::STR || pn->second.s.empty()))
            die("INVALID_ARGUMENT", "saving planName must be non-empty");
        auto icon = f.find("iconName");
        if (icon != f.end() && (icon->second.kind != VKind::STR || icon->second.s.empty()))
            die("INVALID_ARGUMENT", "saving iconName must be non-empty");
        auto style = f.find("iconStyle");
        if (style != f.end() && (style->second.kind != VKind::INT || (style->second.i != 0 && style->second.i != 3)))
            die("INVALID_ARGUMENT", "saving iconStyle must be 0 or 3");
        auto col = f.find("iconColorHex");
        if (col != f.end() && col->second.kind != VKind::NUL &&
            (col->second.kind != VKind::STR || !is_hex_color(col->second.s)))
            die("INVALID_ARGUMENT", "saving iconColorHex must be null or #RRGGBB/#AARRGGBB/empty");
        auto sp = f.find("savedPrice");
        if (sp != f.end() && sp->second.kind != VKind::NUL &&
            (sp->second.kind != VKind::STR || !is_strict_decimal(sp->second.s)))
            die("INVALID_ARGUMENT", "saving savedPrice must be null or a strict decimal string");
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "saving status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "saving soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
    else if (cls == "ICAssetSortModel") {
        auto ai = f.find("accountIDs");
        if (ai != f.end() && ai->second.kind != VKind::STR && ai->second.kind != VKind::BIN)
            die("INVALID_ARGUMENT", "accountIDs must be a base64 NSKeyedArchiver plist");
        auto bj = f.find("bookAccountIDsJson");
        if (bj != f.end() && bj->second.kind != VKind::STR)
            die("INVALID_ARGUMENT", "bookAccountIDsJson must be a string");
    }
    else if (cls == "ICBudgetModel") {
        auto b = f.find("budget");
        if (b != f.end() && b->second.kind != VKind::NUL) {
            if (b->second.kind != VKind::STR ||
                (!b->second.s.empty() && (!is_strict_decimal(b->second.s) || b->second.s[0] == '-')))
                die("INVALID_ARGUMENT", "budget must be null, empty, or a non-negative strict decimal string");
        }
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "budget status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "budget soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
    else if (cls == "ICMutipleBookModel") {
        auto title = f.find("title");
        if (title != f.end() && (title->second.kind != VKind::STR || title->second.s.empty() || title->second.s.size() > 300))
            die("INVALID_ARGUMENT", "book title must be 1..300 bytes");
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "book status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "book soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
    else if (cls == "PSRegularAccountingModel") {
        auto nm = f.find("name");
        if (nm != f.end() && (nm->second.kind != VKind::STR || nm->second.s.empty()))
            die("INVALID_ARGUMENT", "recurring plan name must be non-empty");
        auto pr = f.find("price");
        if (pr != f.end() && (pr->second.kind != VKind::STR || !is_strict_decimal(pr->second.s) ||
                              pr->second.s[0] == '-' || std::strtod(pr->second.s.c_str(), nullptr) <= 0.0))
            die("INVALID_ARGUMENT", "recurring plan price must be a positive strict decimal");
        auto rt = f.find("repeatType");
        if (rt != f.end() && (rt->second.kind != VKind::INT || rt->second.i < 0 || rt->second.i > 2))
            die("INVALID_ARGUMENT", "recurring repeatType must be 0, 1, or 2");
        auto iv = f.find("interval");
        if (iv != f.end() && (iv->second.kind != VKind::INT || iv->second.i < 1))
            die("INVALID_ARGUMENT", "recurring interval must be >= 1");
        auto mc = f.find("maxCount");
        if (mc != f.end() && (mc->second.kind != VKind::INT || mc->second.i < 0))
            die("INVALID_ARGUMENT", "recurring maxCount must be >= 0");
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "recurring status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "recurring soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
    else if (cls == "ICTempleteModel") {
        auto nm = f.find("templateName");
        if (nm != f.end() && (nm->second.kind != VKind::STR || nm->second.s.empty()))
            die("INVALID_ARGUMENT", "templateName must be non-empty");
        auto pr = f.find("price");
        if (pr != f.end() && pr->second.kind != VKind::NUL) {
            if (pr->second.kind != VKind::STR ||
                (!pr->second.s.empty() && (!is_strict_decimal(pr->second.s) || pr->second.s[0] == '-')))
                die("INVALID_ARGUMENT", "template price must be null, empty, or non-negative strict decimal");
        }
        auto idx = f.find("index");
        if (idx != f.end() && (idx->second.kind != VKind::INT || idx->second.i < 0))
            die("INVALID_ARGUMENT", "template index must be >= 0");
        auto st = f.find("status");
        if (st != f.end()) {
            if (st->second.kind != VKind::INT || st->second.i != 2)
                die("WRITE_SCOPE_DENIED", "template status may only be set to 2 (soft delete)");
            auto ss = f.find("syncStatus");
            auto mt = f.find("modifyTp");
            if (ss == f.end() || ss->second.kind != VKind::INT || ss->second.i != 0 ||
                mt == f.end() || mt->second.kind != VKind::DOUBLE) {
                die("WRITE_SCOPE_DENIED", "template soft delete requires syncStatus=0 and a modifyTp double");
            }
        }
    }
}

FieldValue empty_field_value()
{
    FieldValue f;
    f.type = "null";
    return f;
}

int cmd_tx(const WriteArgs& a)
{
    if (a.tx_file.empty()) die("INVALID_ARGUMENT", "--tx-file is required");
    std::vector<TxOp> ops = parse_tx_file(a.tx_file);
    for (const auto& op : ops) {
        if (!tx_classes().count(op.cls)) die("WRITE_SCOPE_DENIED", "class is not managed by tx: " + op.cls);
        if (op.op == "update" || op.op == "create") {
            if (op.set_fields.empty()) die("INVALID_ARGUMENT", "tx " + op.op + " needs at least one set field");
        }
        if (op.op == "update" || op.op == "delete") {
            if (op.expect_fields.empty()) die("INVALID_ARGUMENT", "tx " + op.op + " needs at least one expect lock");
        }
        if (op.op == "create" && !op.expect_fields.empty())
            die("INVALID_ARGUMENT", "tx create does not accept expect locks");
        if (op.op == "delete") {
            if (op.cls != "ICRecordTagModel" && op.cls != "ICRecordTagGroupModel") {
                die("WRITE_SCOPE_DENIED", "tx delete is limited to ICRecordTagModel and ICRecordTagGroupModel");
            }
            if (!op.set_fields.empty()) die("INVALID_ARGUMENT", "tx delete does not accept set fields");
        }
    }
    std::set<std::string> targets;
    for (const auto& op : ops) {
        if (!targets.insert(op.cls + "\n" + op.pk).second) die("INVALID_ARGUMENT", "duplicate tx target: " + op.pk);
    }

    int format = 0;
    uint64_t schema = 0;
    realm_t* realm = open_writer_realm(a, format, schema);
    auto cleanup = [&]() { realm_release(realm); };

    if (!realm_begin_write(realm)) {
        std::string e = realm_error_text();
        cleanup();
        die("REALM_WRITE_FAILED", "realm_begin_write failed: " + e);
    }
    auto fail_rollback = [&](const std::string& code, const std::string& msg) {
        realm_rollback(realm);
        realm_release(realm);
        die(code, msg);
    };

    struct OpResult {
        std::map<std::string, FieldValue> before;
        std::map<std::string, FieldValue> after;
    };
    std::vector<OpResult> results(ops.size());

    for (size_t oi = 0; oi < ops.size(); ++oi) {
        const TxOp& op = ops[oi];
        realm_class_key_t cls_key = require_class(realm, op.cls);
        std::map<std::string, Prop> props;
        auto add_props = [&](const std::map<std::string, Val>& fields) {
            for (const auto& [name, val] : fields) {
                if (props.count(name)) continue;
                Prop p = lookup_prop(realm, cls_key, name);
                if (!val_matches_schema(val, p)) {
                    fail_rollback("INVALID_ARGUMENT", "value kind does not match schema for " + op.cls + "." + name);
                }
                props[name] = p;
            }
        };
        add_props(op.expect_fields);
        add_props(op.set_fields);
        const auto& allow = (op.op == "create") ? tx_create_allow(op.cls) : tx_set_allow(op.cls);
        for (const auto& [name, val] : op.set_fields) {
            if (!allow.count(name)) {
                fail_rollback("WRITE_SCOPE_DENIED", "field is not writable by tx for " + op.cls + ": " + name);
            }
        }

        realm_value_t pkv = pkv_from_string(op.pk);
        if (op.op == "create") {
            validate_create_invariants(op.cls, op.pk, op.set_fields);
            bool exists = false;
            realm_object_t* existing = realm_object_find_with_primary_key(realm, cls_key, pkv, &exists);
            if (existing) realm_release(existing);
            if (exists) fail_rollback("DUPLICATE_PKEY", op.cls + " pKey already exists: " + op.pk);
            realm_object_t* obj = realm_object_create_with_primary_key(realm, cls_key, pkv);
            if (!obj) {
                fail_rollback("REALM_WRITE_FAILED", "realm_object_create_with_primary_key failed: " + realm_error_text());
            }
            for (const auto& [name, val] : op.set_fields) {
                realm_value_t rv = to_realm_value(val);
                if (!realm_set_value(obj, props.at(name).key, rv, false)) {
                    realm_release(obj);
                    fail_rollback("REALM_WRITE_FAILED", "realm_set_value failed for " + name + ": " + realm_error_text());
                }
            }
            realm_release(obj);
            continue;
        }

        bool found = false;
        realm_object_t* obj = realm_object_find_with_primary_key(realm, cls_key, pkv, &found);
        if (!obj || !found) {
            fail_rollback("TARGET_NOT_FOUND", op.cls + " target not found: " + op.pk);
        }
        if (op.op == "update" && op.cls == "ICRecordModel") {
            realm_property_key_t type_key = lookup_prop(realm, cls_key, "type").key;
            FieldValue tv = get_value(realm, obj, type_key);
            const bool plain = (tv.type == "int" && (tv.i == 0 || tv.i == 1));
            if (!plain) {
                static const std::set<std::string> relabel = {
                    "typePkey", "typeIconTitle", "typeIconName", "modifyTp", "syncStatus"};
                static const std::set<std::string> soft_del = {
                    "status", "modifyTp", "syncStatus"};
                static const std::set<std::string> transfer_edit = {
                    "price", "fromAccountID", "toAccountID", "remark", "timestamp", "mutipleBookPkey",
                    "modifyTp", "syncStatus"};
                static const std::set<std::string> transfer_fee_link = {
                    "feePrice", "feeRelatedPkey", "feeInAssetPkey", "modifyTp", "syncStatus"};
                static const std::set<std::string> fee_partner_edit = {
                    "price", "accountID", "modifyTp", "syncStatus"};
                static const std::set<std::string> reimburse_settle = {
                    "claimStatusType", "toAccountID", "fromAccountID", "isCustomClaim", "realClaimPrice",
                    "price", "modifyTp", "syncStatus"};
                bool safe_relabel = tv.type == "int";
                for (const auto& [name, val] : op.set_fields) {
                    if (!relabel.count(name)) { safe_relabel = false; break; }
                }
                bool safe_del = (tv.type == "int" && (tv.i == 3 || tv.i == 4 || tv.i == 5) &&
                                 op.set_fields.count("status") &&
                                 op.set_fields.at("status").kind == VKind::INT &&
                                 op.set_fields.at("status").i == 2);
                if (safe_del) {
                    for (const auto& [name, val] : op.set_fields) {
                        if (!soft_del.count(name)) { safe_del = false; break; }
                    }
                }
                auto is_empty_str_or_null = [&](const char* fname) -> bool {
                    FieldValue fv = get_value(realm, obj, lookup_prop(realm, cls_key, fname).key);
                    return fv.type == "null" || (fv.type == "string" && fv.str.empty());
                };
                auto is_zero_num_or_empty = [&](const char* fname) -> bool {
                    FieldValue fv = get_value(realm, obj, lookup_prop(realm, cls_key, fname).key);
                    if (fv.type == "null") return true;
                    if (fv.type == "string") {
                        if (fv.str.empty()) return true;
                        if (!is_strict_decimal(fv.str)) return false;
                        return std::strtod(fv.str.c_str(), nullptr) == 0.0;
                    }
                    return false;
                };
                auto is_int_zero = [&](const char* fname) -> bool {
                    FieldValue fv = get_value(realm, obj, lookup_prop(realm, cls_key, fname).key);
                    return fv.type == "int" && fv.i == 0;
                };
                auto is_bool_false = [&](const char* fname) -> bool {
                    FieldValue fv = get_value(realm, obj, lookup_prop(realm, cls_key, fname).key);
                    return fv.type == "bool" && !fv.b;
                };
                auto check_simple_transfer_obj = [&]() {
                    if (!is_int_zero("transferType") ||
                        !is_empty_str_or_null("feeRelatedPkey") || !is_empty_str_or_null("discountRelatedPkey") ||
                        !is_empty_str_or_null("refundRelatedPkey") || !is_empty_str_or_null("claimId") ||
                        !is_empty_str_or_null("installmentPKey") || !is_empty_str_or_null("originalInstallmentPKey") ||
                        !is_empty_str_or_null("combinationRelatedPkey") || !is_empty_str_or_null("autoAccountKey") ||
                        !is_zero_num_or_empty("feePrice") || !is_zero_num_or_empty("discountPrice") ||
                        !is_zero_num_or_empty("refundPrice") || !is_zero_num_or_empty("extraPrice") ||
                        !is_int_zero("claimStatusType") || !is_int_zero("refundStatusType") ||
                        !is_int_zero("combinationFlag") || !is_bool_false("isAutoRecord") ||
                        !is_bool_false("isOriginInstallment") || !is_bool_false("isNotCountAsset")) {
                        realm_release(obj);
                        fail_rollback("UNSUPPORTED_TRANSFER_TYPE",
                                      "only simple type=3, transferType=0 transfers without fee/discount/refund/claim/installment/combination links may be modified");
                    }
                };
                auto check_transfer_accounts = [&](const std::string& fid, const std::string& tid) {
                    if (fid.empty() || tid.empty() || fid == tid) {
                        realm_release(obj);
                        fail_rollback("INVALID_ARGUMENT", "transfer must have distinct non-empty fromAccountID and toAccountID");
                    }
                    FieldValue rcur = get_value(realm, obj, lookup_prop(realm, cls_key, "currency").key);
                    realm_class_key_t asset_cls = require_class(realm, "ICAssetModel");
                    realm_property_key_t acur_key = lookup_prop(realm, asset_cls, "currency").key;
                    realm_property_key_t atype_key = lookup_prop(realm, asset_cls, "accountType").key;
                    for (const std::string& aid : {fid, tid}) {
                        bool af = false;
                        realm_object_t* aobj = realm_object_find_with_primary_key(realm, asset_cls, pkv_from_string(aid), &af);
                        if (!aobj || !af) {
                            if (aobj) realm_release(aobj);
                            realm_release(obj);
                            fail_rollback("ACCOUNT_NOT_FOUND", "transfer account not found: " + aid);
                        }
                        FieldValue acur = get_value(realm, aobj, acur_key);
                        FieldValue atype = get_value(realm, aobj, atype_key);
                        realm_release(aobj);
                        if (atype.type == "int" && atype.i == 2) {
                            realm_release(obj);
                            fail_rollback("TRANSFER_LINKED_TO_DEBT", "transfer involves a borrow/lend debt account");
                        }
                        if (rcur.type != "string" || acur.type != "string" || acur.str != rcur.str) {
                            realm_release(obj);
                            fail_rollback("UNSUPPORTED_TRANSFER_TYPE", "cross-currency transfers are not supported by direct write");
                        }
                    }
                };
                auto check_fee_linkable_transfer_obj = [&]() {
                    if (!is_int_zero("transferType") ||
                        !is_empty_str_or_null("discountRelatedPkey") ||
                        !is_empty_str_or_null("refundRelatedPkey") || !is_empty_str_or_null("claimId") ||
                        !is_empty_str_or_null("installmentPKey") || !is_empty_str_or_null("originalInstallmentPKey") ||
                        !is_empty_str_or_null("combinationRelatedPkey") || !is_empty_str_or_null("autoAccountKey") ||
                        !is_zero_num_or_empty("discountPrice") ||
                        !is_zero_num_or_empty("refundPrice") || !is_zero_num_or_empty("extraPrice") ||
                        !is_int_zero("claimStatusType") || !is_int_zero("refundStatusType") ||
                        !is_int_zero("combinationFlag") || !is_bool_false("isAutoRecord") ||
                        !is_bool_false("isOriginInstallment") || !is_bool_false("isNotCountAsset")) {
                        realm_release(obj);
                        fail_rollback("UNSUPPORTED_TRANSFER_TYPE",
                                      "only simple type=3, transferType=0 transfers without claim/refund/discount/installment/combination links may manage fees");
                    }
                };
                bool safe_transfer = false;
                if (tv.type == "int" && tv.i == 3 && !safe_relabel) {
                    FieldValue ttv = get_value(realm, obj, lookup_prop(realm, cls_key, "transferType").key);
                    if (ttv.type == "int" && (ttv.i == 4 || ttv.i == 5 || ttv.i == 6) && safe_del &&
                        !is_empty_str_or_null("installmentPKey") && is_bool_false("isOriginInstallment")) {
                        safe_transfer = true;
                    }
                    else if (ttv.type == "int" && ttv.i == 1) {
                        if (safe_del) {
                            safe_transfer = true;
                        }
                        else if (op.set_fields.count("modifyTp") &&
                                 op.set_fields.count("syncStatus") &&
                                 op.set_fields.at("syncStatus").kind == VKind::INT &&
                                 op.set_fields.at("syncStatus").i == 0) {
                            safe_transfer = true;
                            for (const auto& [name, val] : op.set_fields) {
                                if (!fee_partner_edit.count(name)) { safe_transfer = false; break; }
                            }
                            if (safe_transfer && op.set_fields.count("price")) {
                                const auto& pv = op.set_fields.at("price");
                                if (pv.kind != VKind::STR || !is_strict_decimal(pv.s) || pv.s[0] == '-' ||
                                    std::strtod(pv.s.c_str(), nullptr) <= 0.0) {
                                    realm_release(obj);
                                    fail_rollback("INVALID_ARGUMENT", "fee price must be a positive strict decimal");
                                }
                            }
                        }
                    }
                    else if (safe_del) {
                        check_simple_transfer_obj();
                        std::string cur_from = get_value(realm, obj, lookup_prop(realm, cls_key, "fromAccountID").key).str;
                        std::string cur_to = get_value(realm, obj, lookup_prop(realm, cls_key, "toAccountID").key).str;
                        check_transfer_accounts(cur_from, cur_to);
                        safe_transfer = true;
                    }
                    else if (op.set_fields.count("modifyTp") &&
                             op.set_fields.count("syncStatus") &&
                             op.set_fields.at("syncStatus").kind == VKind::INT &&
                             op.set_fields.at("syncStatus").i == 0) {
                        bool is_fee_link = !op.set_fields.empty();
                        for (const auto& [name, val] : op.set_fields) {
                            if (!transfer_fee_link.count(name)) { is_fee_link = false; break; }
                        }
                        if (is_fee_link &&
                            (op.set_fields.count("feePrice") || op.set_fields.count("feeRelatedPkey") || op.set_fields.count("feeInAssetPkey"))) {
                            check_fee_linkable_transfer_obj();
                            std::string cur_from = get_value(realm, obj, lookup_prop(realm, cls_key, "fromAccountID").key).str;
                            std::string cur_to = get_value(realm, obj, lookup_prop(realm, cls_key, "toAccountID").key).str;
                            check_transfer_accounts(cur_from, cur_to);
                            safe_transfer = true;
                        }
                        else if (op.expect_fields.count("transferType")) {
                            check_simple_transfer_obj();
                            safe_transfer = true;
                            for (const auto& [name, val] : op.set_fields) {
                                if (!transfer_edit.count(name)) { safe_transfer = false; break; }
                            }
                            if (safe_transfer) {
                                if (op.set_fields.count("price")) {
                                    const auto& pv = op.set_fields.at("price");
                                    if (pv.kind != VKind::STR || !is_strict_decimal(pv.s) || pv.s[0] == '-' ||
                                        std::strtod(pv.s.c_str(), nullptr) <= 0.0) {
                                        realm_release(obj);
                                        fail_rollback("INVALID_ARGUMENT", "transfer price must be a positive strict decimal");
                                    }
                                }
                                std::string eff_from = op.set_fields.count("fromAccountID")
                                    ? (op.set_fields.at("fromAccountID").kind == VKind::STR ? op.set_fields.at("fromAccountID").s : "")
                                    : get_value(realm, obj, lookup_prop(realm, cls_key, "fromAccountID").key).str;
                                std::string eff_to = op.set_fields.count("toAccountID")
                                    ? (op.set_fields.at("toAccountID").kind == VKind::STR ? op.set_fields.at("toAccountID").s : "")
                                    : get_value(realm, obj, lookup_prop(realm, cls_key, "toAccountID").key).str;
                                check_transfer_accounts(eff_from, eff_to);
                            }
                        }
                    }
                }
                bool safe_refund = false;
                if (tv.type == "int" && tv.i == 5 && !safe_relabel && safe_del) {
                    safe_refund = true;
                }
                bool safe_anchor_del = false;
                if (tv.type == "int" && tv.i == 2 && !safe_relabel &&
                    op.set_fields.count("status") &&
                    op.set_fields.at("status").kind == VKind::INT &&
                    op.set_fields.at("status").i == 2 &&
                    op.set_fields.count("syncStatus") &&
                    op.set_fields.at("syncStatus").kind == VKind::INT &&
                    op.set_fields.at("syncStatus").i == 0 &&
                    op.set_fields.count("modifyTp") &&
                    op.set_fields.at("modifyTp").kind == VKind::DOUBLE) {
                    safe_anchor_del = true;
                    for (const auto& [name, val] : op.set_fields) {
                        if (!soft_del.count(name)) { safe_anchor_del = false; break; }
                    }
                    if (safe_anchor_del) {
                        FieldValue aid = get_value(realm, obj, lookup_prop(realm, cls_key, "accountID").key);
                        bool deleting_owner = false;
                        if (aid.type == "string" && !aid.str.empty()) {
                            for (const auto& other : ops) {
                                if (other.op == "update" && other.cls == "ICAssetModel" && other.pk == aid.str &&
                                    other.set_fields.count("status") &&
                                    other.set_fields.at("status").kind == VKind::INT &&
                                    other.set_fields.at("status").i == 2) {
                                    deleting_owner = true;
                                    break;
                                }
                            }
                        }
                        if (!deleting_owner) safe_anchor_del = false;
                    }
                }
                bool safe_reimburse = false;
                if (tv.type == "int" && tv.i == 4 && !safe_relabel) {
                    if (!is_empty_str_or_null("refundRelatedPkey") || !is_empty_str_or_null("combinationRelatedPkey")) {
                        realm_release(obj);
                        fail_rollback("UNSUPPORTED_RECORD_TYPE",
                                      "reimbursement record carries refund/combination linkage");
                    }
                    bool has_inst = !is_empty_str_or_null("installmentPKey");
                    if (has_inst) {
                        if (safe_del && is_bool_false("isOriginInstallment") && is_int_zero("claimStatusType")) {
                            safe_reimburse = true;
                        }
                        else {
                            realm_release(obj);
                            fail_rollback("UNSUPPORTED_RECORD_TYPE",
                                          "reimbursement record carries installment linkage");
                        }
                    }
                    else if (safe_del) {
                        safe_reimburse = true;
                    }
                    else {
                        FieldValue cstv = get_value(realm, obj, lookup_prop(realm, cls_key, "claimStatusType").key);
                        if (cstv.type == "int" && cstv.i == 0 &&
                            op.set_fields.count("claimStatusType") &&
                            op.set_fields.at("claimStatusType").kind == VKind::INT &&
                            op.set_fields.at("claimStatusType").i == 1 &&
                            op.set_fields.count("syncStatus") &&
                            op.set_fields.at("syncStatus").kind == VKind::INT &&
                            op.set_fields.at("syncStatus").i == 0) {
                            safe_reimburse = true;
                            for (const auto& [name, val] : op.set_fields) {
                                if (!reimburse_settle.count(name)) { safe_reimburse = false; break; }
                            }
                        }
                    }
                }
                if (!safe_relabel && !safe_del && !safe_transfer && !safe_reimburse && !safe_refund && !safe_anchor_del) {
                    realm_release(obj);
                    fail_rollback("UNSUPPORTED_RECORD_TYPE",
                                  "only type 0/1 records, simple type=3 transfers/fees, type=5 refunds, or pending type=4 reimbursements may be modified");
                }
            }
        }
        if (op.cls == "ICAssetSortModel") {
            realm_property_key_t mt_key = lookup_prop(realm, cls_key, "modelType").key;
            FieldValue mt = get_value(realm, obj, mt_key);
            if (mt.type != "int" || mt.i != 0) {
                realm_release(obj);
                fail_rollback("WRITE_SCOPE_DENIED", "only modelType=0 asset sort rows may be updated");
            }
        }
        if (op.cls == "PSRegularAccountingModel") {
            realm_property_key_t inst_key = lookup_prop(realm, cls_key, "isInstallment").key;
            FieldValue iv = get_value(realm, obj, inst_key);
            if (iv.type == "bool" && iv.b) {
                static const std::set<std::string> inst_del = {"status", "modifyTp", "syncStatus"};
                static const std::set<std::string> inst_arch = {"isArchived", "modifyTp", "syncStatus"};
                bool ok_del = (op.set_fields.count("status") &&
                               op.set_fields.at("status").kind == VKind::INT &&
                               op.set_fields.at("status").i == 2 &&
                               op.set_fields.count("syncStatus") &&
                               op.set_fields.at("syncStatus").kind == VKind::INT &&
                               op.set_fields.at("syncStatus").i == 0 &&
                               op.set_fields.count("modifyTp") &&
                               op.set_fields.at("modifyTp").kind == VKind::DOUBLE);
                if (ok_del) {
                    for (const auto& [name, val] : op.set_fields) {
                        if (!inst_del.count(name)) { ok_del = false; break; }
                    }
                }
                bool ok_arch = (op.set_fields.count("isArchived") &&
                                op.set_fields.at("isArchived").kind == VKind::BOOL &&
                                op.set_fields.count("syncStatus") &&
                                op.set_fields.at("syncStatus").kind == VKind::INT &&
                                op.set_fields.at("syncStatus").i == 0 &&
                                op.set_fields.count("modifyTp") &&
                                op.set_fields.at("modifyTp").kind == VKind::DOUBLE);
                if (ok_arch) {
                    for (const auto& [name, val] : op.set_fields) {
                        if (!inst_arch.count(name)) { ok_arch = false; break; }
                    }
                }
                if (!ok_del && !ok_arch) {
                    realm_release(obj);
                    fail_rollback("WRITE_SCOPE_DENIED",
                                  "installment plans only allow status=2 soft-delete or isArchived updates in place");
                }
            }
        }
        for (const auto& [name, val] : op.expect_fields) {
            FieldValue cur = get_value(realm, obj, props.at(name).key);
            if (!field_equals(cur, val)) {
                realm_release(obj);
                fail_rollback("LOCK_MISMATCH", "optimistic lock mismatch on " + op.cls + "." + name + " for " + op.pk);
            }
            results[oi].before[name] = cur;
        }
        if (op.op == "delete") {
            if (!realm_object_delete(obj)) {
                realm_release(obj);
                fail_rollback("REALM_WRITE_FAILED", "realm_object_delete failed: " + realm_error_text());
            }
            realm_release(obj);
            continue;
        }
        validate_update_invariants(op.cls, op.set_fields);
        for (const auto& [name, val] : op.set_fields) {
            if (!results[oi].before.count(name)) {
                results[oi].before[name] = get_value(realm, obj, props.at(name).key);
            }
            realm_value_t rv = to_realm_value(val);
            if (!realm_set_value(obj, props.at(name).key, rv, false)) {
                realm_release(obj);
                fail_rollback("REALM_WRITE_FAILED", "realm_set_value failed for " + name + ": " + realm_error_text());
            }
        }
        realm_release(obj);
    }

    if (!realm_commit(realm)) {
        std::string e = realm_error_text();
        cleanup();
        die("REALM_COMMIT_FAILED", "realm_commit failed: " + e);
    }

    // Post-commit verification on the same opened realm.
    for (size_t oi = 0; oi < ops.size(); ++oi) {
        const TxOp& op = ops[oi];
        realm_class_key_t cls_key = require_class(realm, op.cls);
        realm_value_t pkv = pkv_from_string(op.pk);
        bool found2 = false;
        realm_object_t* obj = realm_object_find_with_primary_key(realm, cls_key, pkv, &found2);
        if (op.op == "delete") {
            if (obj) realm_release(obj);
            if (found2) {
                cleanup();
                die("READBACK_FAILED", "post-commit readback: deleted " + op.cls + " still exists: " + op.pk);
            }
            continue;
        }
        if (!obj || !found2) {
            cleanup();
            die("READBACK_FAILED", "post-commit readback: " + op.cls + " not found: " + op.pk);
        }
        for (const auto& [name, val] : op.set_fields) {
            Prop p = lookup_prop(realm, cls_key, name);
            FieldValue fv = get_value(realm, obj, p.key);
            if (!field_equals(fv, val)) {
                realm_release(obj);
                cleanup();
                die("READBACK_FAILED", "post-commit readback mismatch for " + op.cls + "." + name);
            }
            results[oi].after[name] = fv;
        }
        realm_release(obj);
    }

    std::ostringstream out;
    out << "{\"ok\":true,\"op\":\"tx\",\"ops\":[";
    for (size_t oi = 0; oi < ops.size(); ++oi) {
        const TxOp& op = ops[oi];
        if (oi) out << ",";
        out << "{\"op\":\"" << op.op << "\",\"class\":\"" << json_escape(op.cls) << "\",\"pKey\":\""
            << json_escape(op.pk) << "\",\"before\":{";
        bool first = true;
        for (const auto& [name, fv] : results[oi].before) {
            if (!first) out << ",";
            first = false;
            out << "\"" << json_escape(name) << "\":" << field_json(fv);
        }
        out << "},\"after\":{";
        first = true;
        for (const auto& [name, fv] : results[oi].after) {
            if (!first) out << ",";
            first = false;
            out << "\"" << json_escape(name) << "\":" << field_json(fv);
        }
        out << "}}";
    }
    out << "]";
    cleanup();

    HeaderInfo after_h = read_header(a.realm);
    require_format23(after_h);
    out << ",\"headerAfter\":" << header_json(after_h) << ",\"format\":" << format
        << ",\"schemaVersion\":" << schema << ",\"sha256Before\":\"" << a.expected_sha256 << "\"}\n";
    std::cout << out.str();
    return 0;
}

#ifdef ICost_WRITER_ENABLE_CREATE_ASSET
// create-asset: create a brand-new, dedicated test/auxiliary account row plus
// add its pKey to the given ICAssetSortModel rows (modelType=0) in one
// transaction.  Used only after isolated-clone rehearsal; the CLI does not
// expose this operation.
int cmd_create_asset(const WriteArgs& a)
{
    int format = 0;
    uint64_t schema = 0;
    if (a.pk.empty()) die("INVALID_ARGUMENT", "--pKey is required");
    if (a.set_fields.empty()) die("INVALID_ARGUMENT", "complete asset fields are required");
    if (a.sort_pk.empty()) die("INVALID_ARGUMENT", "at least one --sort-pKey is required");
    size_t n = a.sort_pk.size();
    if (a.sort_expect_account_ids.size() != n || a.sort_account_ids.size() != n ||
        a.sort_book_json.size() != n || a.sort_modify_tp.size() != n || a.sort_timestamp.size() != n) {
        die("INVALID_ARGUMENT", "sort row argument arrays must have equal lengths");
    }

    realm_t* realm = open_writer_realm(a, format, schema);
    auto cleanup = [&]() { realm_release(realm); };

    realm_class_key_t asset_key = require_class(realm, "ICAssetModel");
    realm_class_key_t sort_key = require_class(realm, "ICAssetSortModel");

    std::map<std::string, Prop> asset_props;
    for (const auto& [name, val] : a.set_fields) {
        if (name == "pKey" || name == "_key") die("INVALID_ARGUMENT", "field must not be set: " + name);
        Prop p = lookup_prop(realm, asset_key, name);
        if (!val_matches_schema(val, p)) die("INVALID_ARGUMENT", "value kind mismatch for " + name);
        asset_props[name] = p;
    }
    for (const char* req : {"accountName", "modifyTp", "syncStatus", "status", "timestamp", "depositType",
                            "accountType", "price", "classifyName", "remark", "iconColorHex", "currency",
                            "isHidden", "isArchieve", "preferBookKey", "groupId", "borrowStartTp", "borrowEndTp",
                            "lovePaymentType", "relation", "noInterestDateNumber", "isNoCount", "isHiddenCount",
                            "noUsedToRecord", "shouldAlarm", "alarmTime", "extraDays", "isCountBillDate",
                            "loanType", "loanCount", "loanHandledCount", "loanStartTp", "debtLimit"}) {
        if (!a.set_fields.count(req)) die("INVALID_ARGUMENT", std::string("missing required asset field: ") + req);
    }
    auto int_field = [&](const char* name) {
        const auto& v = a.set_fields.at(name);
        if (v.kind != VKind::INT) die("INVALID_ARGUMENT", std::string("field must be int: ") + name);
        return v.i;
    };
    auto dbl_field = [&](const char* name) {
        const auto& v = a.set_fields.at(name);
        if (v.kind != VKind::DOUBLE) die("INVALID_ARGUMENT", std::string("field must be double: ") + name);
        return v.d;
    };
    auto str_field = [&](const char* name) -> const std::string& {
        const auto& v = a.set_fields.at(name);
        if (v.kind != VKind::STR) die("INVALID_ARGUMENT", std::string("field must be string: ") + name);
        return v.s;
    };
    if (str_field("accountName").empty()) die("INVALID_ARGUMENT", "accountName must not be empty");
    if (str_field("accountName").size() > 300) die("INVALID_ARGUMENT", "accountName too long");
    if (str_field("currency").size() != 3) die("INVALID_ARGUMENT", "currency must be a 3-letter code");
    if (!is_strict_decimal(str_field("price"))) die("INVALID_ARGUMENT", "price must be a strict decimal string");
    if (int_field("status") != 1) die("INVALID_ARGUMENT", "new account must have status=1");
    if (int_field("syncStatus") != 0) die("INVALID_ARGUMENT", "new account must have syncStatus=0");
    if (int_field("accountType") < 0 || int_field("accountType") > 10) die("INVALID_ARGUMENT", "bad accountType");
    if (int_field("depositType") != 0 && int_field("depositType") != 1) die("INVALID_ARGUMENT", "bad depositType");
    if (a.set_fields.at("isHidden").kind != VKind::BOOL || a.set_fields.at("isHidden").b ||
        a.set_fields.at("isArchieve").kind != VKind::BOOL || a.set_fields.at("isArchieve").b) {
        die("INVALID_ARGUMENT", "new account must not be hidden or archived");
    }
    if (dbl_field("modifyTp") <= 0) die("INVALID_ARGUMENT", "modifyTp must be positive");
    if (dbl_field("timestamp") < 0) die("INVALID_ARGUMENT", "timestamp must be >= 0");
    if (dbl_field("borrowStartTp") <= 0) die("INVALID_ARGUMENT", "borrowStartTp must be positive");

    std::map<std::string, Prop> sort_props;
    for (const char* name : {"accountIDs", "bookAccountIDsJson", "modifyTp", "timestamp", "syncStatus",
                             "modelType", "status"}) {
        sort_props[name] = lookup_prop(realm, sort_key, name);
    }
    bool acc_bin = sort_props.at("accountIDs").type == RLM_PROPERTY_TYPE_BINARY;
    bool book_bin = sort_props.at("bookAccountIDsJson").type == RLM_PROPERTY_TYPE_BINARY;
    std::vector<std::string> acc_expect_bytes;
    std::vector<std::string> acc_new_bytes;
    std::vector<std::string> book_expect_bytes;
    std::vector<double> sort_mt;
    std::vector<double> sort_ts;
    for (size_t i = 0; i < n; ++i) {
        char* e1 = nullptr;
        char* e2 = nullptr;
        double mt = std::strtod(a.sort_modify_tp[i].c_str(), &e1);
        double ts = std::strtod(a.sort_timestamp[i].c_str(), &e2);
        if (!e1 || *e1 || !e2 || *e2 || !std::isfinite(mt) || !std::isfinite(ts) || mt <= 0 || ts <= 0) {
            die("INVALID_ARGUMENT", "bad sort modifyTp/timestamp");
        }
        sort_mt.push_back(mt);
        sort_ts.push_back(ts);
        if (a.sort_account_ids[i].rfind("YnBsaXN0", 0) != 0)
            die("INVALID_ARGUMENT", "sort accountIDs must be a base64 NSKeyedArchiver plist");
        acc_expect_bytes.push_back(acc_bin ? base64_decode(a.sort_expect_account_ids[i]) : a.sort_expect_account_ids[i]);
        acc_new_bytes.push_back(acc_bin ? base64_decode(a.sort_account_ids[i]) : a.sort_account_ids[i]);
        // The real pKey must be present in the decoded plist bytes and in the JSON.
        if (acc_new_bytes[i].find(a.pk) == std::string::npos ||
            acc_new_bytes[i].size() <= acc_expect_bytes[i].size())
            die("INVALID_ARGUMENT", "decode check failed: new sort accountIDs must add the new account pKey");
        if (a.sort_book_json[i].find(a.pk) == std::string::npos)
            die("INVALID_ARGUMENT", "sort bookAccountIDsJson must contain the new account pKey");
        book_expect_bytes.push_back(a.sort_book_json[i]);
    }

    if (!realm_begin_write(realm)) {
        std::string e = realm_error_text();
        cleanup();
        die("REALM_WRITE_FAILED", "realm_begin_write failed: " + e);
    }
    auto fail_rollback = [&](const std::string& code, const std::string& msg) {
        realm_rollback(realm);
        realm_release(realm);
        die(code, msg);
    };

    // New pKey must not exist.
    realm_value_t pkv = pkv_from_string(a.pk);
    bool exists = false;
    realm_object_t* existing = realm_object_find_with_primary_key(realm, asset_key, pkv, &exists);
    if (existing) realm_release(existing);
    if (exists) fail_rollback("DUPLICATE_PKEY", "account pKey already exists: " + a.pk);

    // Resolve and lock all sort rows before any mutation.
    std::vector<realm_object_t*> srows;
    for (size_t i = 0; i < n; ++i) {
        bool sfound = false;
        realm_object_t* sobj = realm_object_find_with_primary_key(realm, sort_key, pkv_from_string(a.sort_pk[i]), &sfound);
        if (!sobj || !sfound) fail_rollback("SORT_ROW_NOT_FOUND", "sort row not found: " + a.sort_pk[i]);
        FieldValue mtv = get_value(realm, sobj, sort_props.at("modelType").key);
        if (mtv.type != "int" || mtv.i != 0) {
            realm_release(sobj);
            fail_rollback("WRITE_SCOPE_DENIED", "sort row is not modelType=0: " + a.sort_pk[i]);
        }
        FieldValue aiv = get_value(realm, sobj, sort_props.at("accountIDs").key);
        bool acc_match = acc_bin ? (aiv.type == "binary" && aiv.bin == acc_expect_bytes[i])
                                 : (aiv.type == "string" && aiv.str == acc_expect_bytes[i]);
        if (!acc_match) {
            realm_release(sobj);
            fail_rollback("LOCK_MISMATCH", "optimistic lock mismatch on sort row accountIDs: " + a.sort_pk[i]);
        }
        srows.push_back(sobj);
    }

    realm_object_t* aobj = realm_object_create_with_primary_key(realm, asset_key, pkv);
    if (!aobj) {
        std::string e = realm_error_text();
        for (auto* s : srows) realm_release(s);
        fail_rollback("REALM_WRITE_FAILED", "realm_object_create_with_primary_key failed: " + e);
    }
    for (const auto& [name, val] : a.set_fields) {
        realm_value_t rv = to_realm_value(val);
        if (!realm_set_value(aobj, asset_props.at(name).key, rv, false)) {
            std::string e = realm_error_text();
            realm_release(aobj);
            for (auto* s : srows) realm_release(s);
            fail_rollback("REALM_WRITE_FAILED", "realm_set_value failed for " + name + ": " + e);
        }
    }

    for (size_t i = 0; i < n; ++i) {
        realm_object_t* sobj = srows[i];
        auto set_str = [&](const char* field, const std::string& val) {
            realm_value_t rv {};
            rv.type = RLM_TYPE_STRING;
            rv.string = {val.data(), val.size()};
            if (!realm_set_value(sobj, sort_props.at(field).key, rv, false)) {
                std::string e = realm_error_text();
                realm_release(aobj);
                for (auto* s : srows) realm_release(s);
                fail_rollback("REALM_WRITE_FAILED", std::string("sort ") + field + " update failed: " + e);
            }
        };
        if (acc_bin) {
            realm_value_t rv {};
            rv.type = RLM_TYPE_BINARY;
            rv.binary = {reinterpret_cast<const uint8_t*>(acc_new_bytes[i].data()), acc_new_bytes[i].size()};
            if (!realm_set_value(sobj, sort_props.at("accountIDs").key, rv, false)) {
                std::string e = realm_error_text();
                realm_release(aobj);
                for (auto* s : srows) realm_release(s);
                fail_rollback("REALM_WRITE_FAILED", "sort accountIDs update failed: " + e);
            }
        }
        else {
            set_str("accountIDs", acc_new_bytes[i]);
        }
        if (book_bin) {
            realm_value_t rv {};
            rv.type = RLM_TYPE_BINARY;
            rv.binary = {reinterpret_cast<const uint8_t*>(book_expect_bytes[i].data()), book_expect_bytes[i].size()};
            if (!realm_set_value(sobj, sort_props.at("bookAccountIDsJson").key, rv, false)) {
                std::string e = realm_error_text();
                realm_release(aobj);
                for (auto* s : srows) realm_release(s);
                fail_rollback("REALM_WRITE_FAILED", "sort bookAccountIDsJson update failed: " + e);
            }
        }
        else {
            set_str("bookAccountIDsJson", book_expect_bytes[i]);
        }
        auto set_num = [&](const char* field, double v) {
            realm_value_t rv {};
            rv.type = RLM_TYPE_DOUBLE;
            rv.dnum = v;
            if (!realm_set_value(sobj, sort_props.at(field).key, rv, false)) {
                std::string e = realm_error_text();
                realm_release(aobj);
                for (auto* s : srows) realm_release(s);
                fail_rollback("REALM_WRITE_FAILED", std::string("sort ") + field + " update failed: " + e);
            }
        };
        set_num("modifyTp", sort_mt[i]);
        set_num("timestamp", sort_ts[i]);
        realm_value_t ss {};
        ss.type = RLM_TYPE_INT;
        ss.integer = 0;
        if (!realm_set_value(sobj, sort_props.at("syncStatus").key, ss, false)) {
            std::string e = realm_error_text();
            realm_release(aobj);
            for (auto* s : srows) realm_release(s);
            fail_rollback("REALM_WRITE_FAILED", "sort syncStatus update failed: " + e);
        }
    }

    if (!realm_commit(realm)) {
        std::string e = realm_error_text();
        realm_release(aobj);
        for (auto* s : srows) realm_release(s);
        cleanup();
        die("REALM_COMMIT_FAILED", "realm_commit failed: " + e);
    }
    realm_release(aobj);
    for (auto* s : srows) realm_release(s);
    srows.clear();

    // Readback.
    bool found2 = false;
    aobj = realm_object_find_with_primary_key(realm, asset_key, pkv, &found2);
    if (!aobj || !found2) {
        cleanup();
        die("READBACK_FAILED", "post-commit readback: asset not found");
    }
    std::ostringstream out;
    out << "{\"ok\":true,\"op\":\"create-asset\",\"pKey\":\"" << json_escape(a.pk) << "\",\"after\":{";
    bool first = true;
    for (const auto& [name, val] : a.set_fields) {
        if (!first) out << ",";
        first = false;
        FieldValue fv = get_value(realm, aobj, asset_props.at(name).key);
        out << "\"" << json_escape(name) << "\":" << field_json(fv);
    }
    out << "},\"sorts\":[";
    for (size_t i = 0; i < n; ++i) {
        bool sfound2 = false;
        realm_object_t* sobj = realm_object_find_with_primary_key(realm, sort_key, pkv_from_string(a.sort_pk[i]), &sfound2);
        if (!sobj || !sfound2) {
            realm_release(aobj);
            cleanup();
            die("READBACK_FAILED", "post-commit readback: sort row not found");
        }
        FieldValue ai = get_value(realm, sobj, sort_props.at("accountIDs").key);
        FieldValue bj = get_value(realm, sobj, sort_props.at("bookAccountIDsJson").key);
        FieldValue mt = get_value(realm, sobj, sort_props.at("modifyTp").key);
        FieldValue ts = get_value(realm, sobj, sort_props.at("timestamp").key);
        FieldValue ss = get_value(realm, sobj, sort_props.at("syncStatus").key);
        realm_release(sobj);
        bool ai_ok = acc_bin ? (ai.type == "binary" && ai.bin == acc_new_bytes[i])
                             : (ai.type == "string" && ai.str == acc_new_bytes[i]);
        bool bj_ok = book_bin ? (bj.type == "binary" && bj.bin == book_expect_bytes[i])
                              : (bj.type == "string" && bj.str == book_expect_bytes[i]);
        if (!ai_ok || !bj_ok) {
            realm_release(aobj);
            cleanup();
            die("READBACK_FAILED", "post-commit readback: sort row content mismatch");
        }
        std::string ai_out = (ai.type == "binary") ? base64_encode(ai.bin) : ai.str;
        std::string bj_out = bj.str;
        if (i) out << ",";
        out << "{\"pKey\":\"" << json_escape(a.sort_pk[i]) << "\",\"modifyTp\":" << field_json(mt)
            << ",\"timestamp\":" << field_json(ts) << ",\"syncStatus\":" << field_json(ss)
            << ",\"accountIDs\":\"" << json_escape(ai_out) << "\",\"bookAccountIDsJson\":\""
            << json_escape(bj_out) << "\"}";
    }
    out << "]";
    realm_release(aobj);
    cleanup();

    HeaderInfo after_h = read_header(a.realm);
    require_format23(after_h);
    out << ",\"headerAfter\":" << header_json(after_h) << ",\"format\":" << format
        << ",\"schemaVersion\":" << schema << ",\"sha256Before\":\"" << a.expected_sha256 << "\"}\n";
    std::cout << out.str();
    return 0;
}

#endif

#include "realm_reader.hpp"

} // namespace

int main(int argc, char** argv)
{
    try {
        if (argc < 3) {
#ifdef ICost_WRITER_ENABLE_CREATE_ASSET
            die("INVALID_ARGUMENT", "usage: icost-realm-writer <info|dump|query|update|create-balance-anchor|tx|create-asset> ...");
#else
            die("INVALID_ARGUMENT", "usage: icost-realm-writer <info|dump|query|update|create-balance-anchor|tx> ...");
#endif
        }
        std::string cmd = argv[1];
        if (cmd == "info") return cmd_info(argv[2]);
        if (cmd == "dump") {
            if (argc != 4) die("INVALID_ARGUMENT", "dump requires <realm_path> <out_json>");
            return cmd_dump(argv[2], argv[3]);
        }
        if (cmd == "query") {
            if (argc != 3) die("INVALID_ARGUMENT", "query requires <snapshot_realm_path>");
            return reader_impl::run_query_command(argv[2]);
        }
        if (cmd == "update") {
            WriteArgs a = parse_write_args(argc, argv);
            return cmd_update(a);
        }
        if (cmd == "create-balance-anchor") {
            WriteArgs a = parse_write_args(argc, argv);
            return cmd_create_balance_anchor(a);
        }
        if (cmd == "tx") {
            WriteArgs a = parse_write_args(argc, argv);
            return cmd_tx(a);
        }
#ifdef ICost_WRITER_ENABLE_CREATE_ASSET
        if (cmd == "create-asset") {
            WriteArgs a = parse_write_args(argc, argv);
            return cmd_create_asset(a);
        }
#endif
        die("INVALID_ARGUMENT", "unknown command: " + cmd);
    }
    catch (const std::exception& e) {
        std::cout << "{\"ok\":false,\"code\":\"EXCEPTION\",\"error\":\"" << json_escape(e.what()) << "\"}\n";
        return 2;
    }
}
