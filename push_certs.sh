#!/bin/bash
# Push certs to new destinations, triggered by new cert detection (smart) or scheduled (always overwrites)
# Note: User that this script runs as will need ssh key auth for the destination and authorized_keys as HOST_USER

HOST="192.168.1.X"                                  # Put Host IP here
HOST_RESTART="/etc/init.d/S99kvmd-nginx restart"    # Put Any necessary restart command here
HOST_USER="admin"                                   # User on host
CERT_LOCATION="/location_of/new_ssl_certs"          # Location of your updated certs
CERT_DESTINATION="/etc/kvmd/user/ssl/server.crt"    # Location and name of Certificate
KEY_DESTINATION="/etc/kvmd/user/ssl/server.key"     # Location and name of Private Key

    # push cert.pem to destination
    scp ${CERT_LOCATION}/cert.pem ${HOST_USER}@${HOST}:${CERT_DESTINATION}
    # push privkey.pem to destination
    scp ${CERT_LOCATION}/privkey.pem ${HOST_USER}@${HOST}:${KEY_DESTINATION}
    # restart service(s)
    ssh root@${HOST} "${HOST_RESTART}"
