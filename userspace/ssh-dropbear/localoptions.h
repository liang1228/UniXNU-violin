/* Dropbear 2025.87 localoptions.h for Violin (Xiaomi Pad 7S Pro, iPadOS 27 arm64e) */
#ifndef DROPBEAR_LOCALOPTIONS_H_
#define DROPBEAR_LOCALOPTIONS_H_

/* Writable host key paths on /private/var (root APFS is read-only) */
#define DSS_PRIV_FILENAME     "/private/var/db/dropbear/dropbear_dss_host_key"
#define RSA_PRIV_FILENAME     "/private/var/db/dropbear/dropbear_rsa_host_key"
#define ECDSA_PRIV_FILENAME   "/private/var/db/dropbear/dropbear_ecdsa_host_key"
#define ED25519_PRIV_FILENAME "/private/var/db/dropbear/dropbear_ed25519_host_key"

/* Security: public-key authentication ONLY (zero password auth) */
#define DROPBEAR_SVR_PASSWORD_AUTH 0
#define DROPBEAR_SVR_PAM_AUTH      0
#define DROPBEAR_SVR_PUBKEY_AUTH   1
#define DROPBEAR_SVR_PUBKEY_OPTIONS 1

/* Modern crypto only */
#define DROPBEAR_DSS     0
#define DROPBEAR_RSA     1
#define DROPBEAR_ECDSA   1
#define DROPBEAR_ED25519 1

/* Server + TCP port forwarding, no X11/MOTD/SFTP external daemon */
#define NON_INETD_MODE 1
#define INETD_MODE     0
#define DROPBEAR_X11FWD 0
#define DO_MOTD        0
#define DROPBEAR_SFTPSERVER 0
#define DROPBEAR_SVR_LOCALTCPFWD  1
#define DROPBEAR_SVR_REMOTETCPFWD 1
#define DROPBEAR_SVR_AGENTFWD     0

/* iPadOS 27 has no utmp/wtmp/lastlog */
#define DISABLE_LASTLOG 1
#define DISABLE_UTMP    1
#define DISABLE_UTMPX   1
#define DISABLE_WTMP    1
#define DISABLE_WTMPX   1

/* Paths including /usr/libexec (where vsh, violin-hotd, dropbear live) */
#define DEFAULT_PATH      "/usr/libexec:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
#define DEFAULT_ROOT_PATH "/usr/libexec:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
#define VIOLIN_FALLBACK_SHELL "/usr/libexec/vsh"

#endif /* DROPBEAR_LOCALOPTIONS_H_ */
