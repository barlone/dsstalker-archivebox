#!/bin/bash

set -o allexport
source gittoken
set +o allexport

git pull  https://barlone:${GITTOKEN}@github.com/barlone/dsstalker-archivebox.git
       