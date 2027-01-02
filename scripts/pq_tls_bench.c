// Local mutual TLS transport exercise. Build with OpenSSL 3.5+:
// cc -O2 scripts/pq_tls_bench.c -lssl -lcrypto -o /tmp/pq_tls_bench
#include <openssl/ssl.h>
#include <openssl/rand.h>
#include <openssl/err.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static void check(int ok) {
    if (!ok) {
        ERR_print_errors_fp(stderr);
        exit(EXIT_FAILURE);
    }
}

static double now(void) {
    struct timespec t;
    check(clock_gettime(CLOCK_MONOTONIC, &t) == 0);
    return t.tv_sec + t.tv_nsec / 1e9;
}

static SSL_CTX *endpoint(const char *name) {
    SSL_CTX *ctx = SSL_CTX_new(TLS_method());
    check(ctx != NULL);
    check(SSL_CTX_set_min_proto_version(ctx, TLS1_3_VERSION));
    check(SSL_CTX_set_max_proto_version(ctx, TLS1_3_VERSION));
    check(SSL_CTX_set1_groups_list(ctx, "X25519MLKEM768"));
    check(SSL_CTX_set1_sigalgs_list(ctx, "mldsa65"));
    check(SSL_CTX_set_ciphersuites(ctx, "TLS_AES_256_GCM_SHA384"));
    SSL_CTX_set_verify(ctx, SSL_VERIFY_PEER | SSL_VERIFY_FAIL_IF_NO_PEER_CERT, NULL);
    check(SSL_CTX_set_num_tickets(ctx, 0));

    EVP_PKEY *key = EVP_PKEY_Q_keygen(NULL, NULL, "ML-DSA-65");
    X509 *cert = X509_new();
    check(key && cert);
    check(X509_set_version(cert, 2));
    check(ASN1_INTEGER_set(X509_get_serialNumber(cert), 1));
    check(X509_gmtime_adj(X509_getm_notBefore(cert), -60) != NULL);
    check(X509_gmtime_adj(X509_getm_notAfter(cert), 3600) != NULL);
    X509_NAME *subject = X509_get_subject_name(cert);
    check(X509_NAME_add_entry_by_txt(subject, "CN", MBSTRING_ASC,
                                    (const unsigned char *)name, -1, -1, 0));
    check(X509_set_issuer_name(cert, subject));
    check(X509_set_pubkey(cert, key));
    check(X509_sign(cert, key, NULL) > 0);
    check(SSL_CTX_use_certificate(ctx, cert));
    check(SSL_CTX_use_PrivateKey(ctx, key));
    X509_free(cert);
    EVP_PKEY_free(key);
    return ctx;
}

static void advance(SSL *peer) {
    int result = SSL_do_handshake(peer);
    if (result != 1)
        check(SSL_get_error(peer, result) == SSL_ERROR_WANT_READ);
}

int main(void) {
    SSL_CTX *client = endpoint("client");
    SSL_CTX *server = endpoint("server");
    check(X509_STORE_add_cert(SSL_CTX_get_cert_store(client), SSL_CTX_get0_certificate(server)));
    check(X509_STORE_add_cert(SSL_CTX_get_cert_store(server), SSL_CTX_get0_certificate(client)));
    const int rounds = 100;
    double elapsed = 0;
    for (int i = 0; i < rounds; i++) {
        BIO *left, *right;
        check(BIO_new_bio_pair(&left, 65536, &right, 65536));
        SSL *a = SSL_new(client);
        SSL *b = SSL_new(server);
        check(a && b);
        SSL_set_bio(a, left, left);
        SSL_set_bio(b, right, right);
        SSL_set_connect_state(a);
        SSL_set_accept_state(b);
        double start = now();
        advance(a);
        advance(b);
        advance(a);
        advance(b);
        elapsed += now() - start;
        check(SSL_is_init_finished(a) && SSL_is_init_finished(b));
        check(SSL_get_verify_result(a) == X509_V_OK && SSL_get_verify_result(b) == X509_V_OK);
        if (i == rounds - 1) {
            unsigned char data[16384], received[16384];
            check(RAND_bytes(data, sizeof data));
            start = now();
            for (int j = 0; j < 8192; j++) {
                check(SSL_write(a, data, sizeof data) == sizeof data);
                check(SSL_read(b, received, sizeof received) == sizeof received);
                check(memcmp(data, received, sizeof data) == 0);
            }
            double seconds = now() - start;
            printf("%s %s, mean handshake %.3f ms, round trip through encrypt/decrypt %.1f MB/s\n",
                   SSL_get0_group_name(a), SSL_get_cipher(a), elapsed * 1000 / rounds,
                   8192.0 * sizeof data / 1e6 / seconds);
        }
        SSL_free(a);
        SSL_free(b);
    }
    SSL_CTX_free(client);
    SSL_CTX_free(server);
}
