from app.analysis.extract import extract, extract_rich


def test_c_extracts_function_and_include():
    src = '#include "billing.h"\nint calculate_total(int x) {\n return lookup_rate(x);\n}\n'
    entities, edges = extract(src, "c_source", "billing.c")
    assert ("billing.h", "include", "billing.c") in entities
    assert ("calculate_total", "c_function", "billing.c") in entities
    assert ("calculate_total", "calls", "lookup_rate", "billing.c") in edges


def test_c_ast_is_function_scoped_and_ignores_comments_and_strings():
    src = """#include <stdio.h>
#include "billing.h"

#define TAX_BPS 825
#define CLAMP_AMT(x) ((x) < 0 ? 0 : (x))

typedef struct {
    long account_id;
    double amount;
} Invoice;

static double helper_round(double v) {
    // fake_call_in_comment(v);
    const char *msg = "not_a_call(123)";
    return v;
}

double calculate_invoice(const Invoice *inv, int (*hook)(double)) {
    double r = helper_round(inv->amount);
    if (r > 0) {
        hook(r);
    }
    return r;
}
"""
    rich = extract_rich(src, "c_source", "billing.c")
    ent_map = {(e.name, e.kind): e for e in rich.entities}

    assert ("stdio.h", "include") in ent_map
    assert ("billing.h", "include") in ent_map
    assert ("TAX_BPS", "c_macro") in ent_map
    assert ("CLAMP_AMT", "c_macro") in ent_map
    assert ("Invoice", "typedef") in ent_map
    assert ("helper_round", "c_function") in ent_map
    assert ("calculate_invoice", "c_function") in ent_map

    # Exact line numbers
    assert ent_map[("helper_round", "c_function")].start_line == 12
    assert ent_map[("calculate_invoice", "c_function")].start_line == 18

    # Function-scoped calls: helper_round has NO calls; calculate_invoice calls helper_round & hook
    call_edges = [(e.source, e.relation, e.target) for e in rich.edges if e.relation.startswith("calls")]
    assert ("calculate_invoice", "calls", "helper_round") in call_edges
    assert ("calculate_invoice", "calls", "hook") in call_edges
    assert not any(e[0] == "helper_round" for e in call_edges)
    assert not any(e[2] in ("fake_call_in_comment", "not_a_call", "if") for e in call_edges)

    # Type usage edge
    assert any(
        e.source == "calculate_invoice" and e.relation == "uses_type" and e.target == "Invoice"
        for e in rich.edges
    )


def test_c_ast_indirect_function_pointer_call_and_proc_sql():
    src = """#include "ar.h"

int post_ar_ledger(BillingOps *ops, long acct_id) {
    ops->validate(acct_id);
    EXEC SQL UPDATE AR_LEDGER SET BALANCE = BALANCE + 10 WHERE ACCT_ID = :acct_id;
    EXEC SQL CALL PKG_BILLING.RECALC_BALANCE(:acct_id);
    return 0;
}
"""
    rich = extract_rich(src, "proc_c", "ar_posting.pc")
    assert any(
        e.source == "post_ar_ledger" and e.relation == "calls_indirect" and e.target == "validate"
        for e in rich.edges
    )
    assert any(
        e.source == "post_ar_ledger" and e.relation == "exec_sql" and e.target == "AR_LEDGER"
        for e in rich.edges
    )
    assert any(
        e.source == "post_ar_ledger" and e.relation == "calls_sql" and e.target == "PKG_BILLING.RECALC_BALANCE"
        for e in rich.edges
    )


def test_sql_extracts_objects():
    src = "CREATE TABLE INVOICE (ID NUMBER); SELECT * FROM CUSTOMER;"
    entities, _ = extract(src, "sql", "schema.sql")
    assert any(e[0].upper() == "INVOICE" for e in entities)
    assert any(e[0].upper() == "CUSTOMER" for e in entities)
