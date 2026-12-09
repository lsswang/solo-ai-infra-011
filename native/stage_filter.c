/*
 * stage_filter.c — 礼堂布场筛选的原生产物（C11，单线程）。
 * ...
 */
#define _GNU_SOURCE
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* 编译时不加 -fvisibility=hidden，默认导出全部全局符号；此宏仅作标记。 */
#ifndef SF_API_EXPORT
#define SF_API_EXPORT
#endif

#define SF_LAYOUT_PACKED  0
#define SF_LAYOUT_STRIDED 1

typedef struct sf_session {
    int32_t n_eq;
    int32_t n_cond;        /* 条件编号词表大小（条件 id 取值范围 [0,n_cond)） */
    int32_t n_words;        /* 每个器材条件位图的 uint64 字数 */
    int32_t n_wh;           /* 库房编号上界 + 1（库房 id 从 0 连续） */

    int32_t *eq_id;
    int32_t *wh;
    int32_t *cap;
    int32_t *reg;
    uint64_t *mask;         /* n_eq * n_words */

    int32_t *sorted_idx;    /* 按 (wh, reg, eq_id) 排序后的器材行号 */
    int32_t *wh_start;      /* n_wh + 1，各库房在 sorted_idx 中的区间 */
} sf_session;

SF_API_EXPORT void sf_destroy(sf_session *s);

SF_API_EXPORT
const char *sf_version(void) { return "stage_filter/1.0.0"; }

static int cmp_eq(const void *a, const void *b, void *ctx) {
    const sf_session *s = (const sf_session *)ctx;
    int32_t i = *(const int32_t *)a;
    int32_t j = *(const int32_t *)b;
    if (s->wh[i] != s->wh[j]) return s->wh[i] < s->wh[j] ? -1 : 1;
    if (s->reg[i] != s->reg[j]) return s->reg[i] < s->reg[j] ? -1 : 1;
    if (s->eq_id[i] != s->eq_id[j]) return s->eq_id[i] < s->eq_id[j] ? -1 : 1;
    return 0;
}

SF_API_EXPORT
sf_session *sf_create(const int32_t *eq_id,
                       const int32_t *eq_wh,
                       const int32_t *eq_cap,
                       const int32_t *eq_reg,
                       int32_t n_eq,
                       const int32_t *eq_cond_off, /* n_eq + 1 */
                       const int32_t *eq_conds,
                       int32_t n_cond) {
    if (n_eq < 0 || n_cond <= 0 || eq_id == NULL || eq_wh == NULL ||
        eq_cap == NULL || eq_reg == NULL || eq_cond_off == NULL ||
        eq_conds == NULL) {
        return NULL;
    }
    sf_session *s = (sf_session *)calloc(1, sizeof(sf_session));
    if (s == NULL) return NULL;

    s->n_eq = n_eq;
    s->n_cond = n_cond;
    s->n_words = (n_cond + 63) / 64;

    s->eq_id = (int32_t *)malloc((size_t)n_eq * sizeof(int32_t));
    s->wh    = (int32_t *)malloc((size_t)n_eq * sizeof(int32_t));
    s->cap   = (int32_t *)malloc((size_t)n_eq * sizeof(int32_t));
    s->reg   = (int32_t *)malloc((size_t)n_eq * sizeof(int32_t));
    s->mask  = (uint64_t *)calloc((size_t)n_eq * (size_t)s->n_words,
                                  sizeof(uint64_t));
    s->sorted_idx = (int32_t *)malloc((size_t)n_eq * sizeof(int32_t));
    if (!s->eq_id || !s->wh || !s->cap || !s->reg || !s->mask ||
        !s->sorted_idx) {
        sf_destroy(s);
        return NULL;
    }

    int32_t max_wh = -1;
    for (int32_t i = 0; i < n_eq; ++i) {
        s->eq_id[i] = eq_id[i];
        s->wh[i]    = eq_wh[i];
        s->cap[i]   = eq_cap[i];
        s->reg[i]   = eq_reg[i];
        s->sorted_idx[i] = i;
        if (eq_wh[i] > max_wh) max_wh = eq_wh[i];

        int32_t c0 = eq_cond_off[i];
        int32_t c1 = eq_cond_off[i + 1];
        uint64_t *m = &s->mask[(size_t)i * (size_t)s->n_words];
        for (int32_t k = c0; k < c1; ++k) {
            int32_t cid = eq_conds[k];
            if (cid >= 0 && cid < n_cond) {
                m[cid >> 6] |= (uint64_t)1 << (cid & 63);
            }
        }
    }
    s->n_wh = max_wh + 1;
    s->wh_start = (int32_t *)calloc((size_t)(s->n_wh + 1), sizeof(int32_t));
    if (s->wh_start == NULL) { sf_destroy(s); return NULL; }

    qsort_r(s->sorted_idx, (size_t)n_eq, sizeof(int32_t), cmp_eq, s);

    /* 排序后库房连续，统计每个库房区间起点。 */
    int32_t pos = 0;
    for (int32_t w = 0; w < s->n_wh; ++w) {
        s->wh_start[w] = pos;
        while (pos < n_eq && s->wh[s->sorted_idx[pos]] == w) ++pos;
    }
    s->wh_start[s->n_wh] = pos;
    return s;
}

SF_API_EXPORT
void sf_destroy(sf_session *s) {
    if (s == NULL) return;
    free(s->eq_id);
    free(s->wh);
    free(s->cap);
    free(s->reg);
    free(s->mask);
    free(s->sorted_idx);
    free(s->wh_start);
    free(s);
}

SF_API_EXPORT
int32_t sf_process(sf_session *s,
                   int32_t layout,
                   int32_t stride,
                   const int32_t *ord_wh,
                   const int32_t *ord_cap,
                   const int32_t *ord_off,
                   const int32_t *ord_conds,
                   int32_t order_begin,
                   int32_t order_end,
                   uint32_t *out,
                   int32_t out_words,
                   int32_t *next_order) {
    if (s == NULL || ord_wh == NULL || ord_cap == NULL ||
        ord_conds == NULL || out == NULL ||
        next_order == NULL || out_words <= 0 ||
        order_begin < 0 || order_end < order_begin) {
        return -1;
    }
    if (layout != SF_LAYOUT_PACKED && layout != SF_LAYOUT_STRIDED) return -1;
    if (layout == SF_LAYOUT_PACKED && ord_off == NULL) return -1;
    if (layout == SF_LAYOUT_STRIDED && stride <= 0) return -1;

    uint64_t *om = (uint64_t *)calloc((size_t)s->n_words, sizeof(uint64_t));
    if (om == NULL) return -1;

    int32_t p = 0;
    int32_t next = order_end;

    for (int32_t oi = order_begin; oi < order_end; ++oi) {
        int32_t ow = ord_wh[oi];
        int32_t need = ord_cap[oi];

        memset(om, 0, (size_t)s->n_words * sizeof(uint64_t));

        int32_t c0, c1;
        if (layout == SF_LAYOUT_PACKED) {
            c0 = ord_off[oi];
            c1 = ord_off[oi + 1];
            for (int32_t k = c0; k < c1; ++k) {
                int32_t cid = ord_conds[k];
                if (cid >= 0 && cid < s->n_cond)
                    om[cid >> 6] |= (uint64_t)1 << (cid & 63);
            }
        } else {
            c0 = oi * stride;
            c1 = c0 + stride;
            for (int32_t k = c0; k < c1; ++k) {
                int32_t cid = ord_conds[k];
                if (cid < 0) break; /* 间隔布局的结束哨兵 */
                if (cid < s->n_cond)
                    om[cid >> 6] |= (uint64_t)1 << (cid & 63);
            }
        }

        int32_t lo = 0, hi = 0;
        if (ow >= 0 && ow < s->n_wh) {
            lo = s->wh_start[ow];
            hi = s->wh_start[ow + 1];
        }
        int32_t slice_n = hi - lo;

        /* 最坏情况下本帧需要 2 + slice_n 个字；放不下就留到下一块。 */
        if (p + 2 + slice_n > out_words) {
            next = oi;
            break;
        }

        uint32_t frame_head = (uint32_t)p;
        out[p++] = (uint32_t)oi;   /* 全局订单号 */
        out[p++] = 0;              /* count 占位，随后回填 */
        uint32_t n = 0;

        for (int32_t pos = lo; pos < hi; ++pos) {
            int32_t ei = s->sorted_idx[pos];
            if (s->cap[ei] < need) continue;

            const uint64_t *em = &s->mask[(size_t)ei * (size_t)s->n_words];
            int32_t ok = 1;
            for (int32_t w = 0; w < s->n_words; ++w) {
                if ((em[w] & om[w]) != om[w]) { ok = 0; break; }
            }
            if (!ok) continue;

            out[p++] = (uint32_t)s->eq_id[ei];
            ++n;
        }

        out[frame_head + 1] = n;
    }

    free(om);
    *next_order = next;
    return p;
}

/* 兼容未导出可见性宏时的声明兜底（编译命令带 -Dsf 导出属性为空亦可）。 */
#ifndef SF_API_EXPORT
#define SF_API_EXPORT
#endif
