.PHONY: test bench demo crash security trace clean

PY ?= python

test:
	$(PY) -m unittest discover -s tests -t . -v

bench:
	$(PY) -m ar.bench

demo:
	$(PY) -m ar.cli demo -n 3

crash:
	$(PY) -m ar.cli crash

security:
	$(PY) -m ar.cli security

report:
	$(PY) -m ar.cli report

clean:
	rm -rf .ar_notes .ar_sandbox .testtmp ar-demo.db ar-demo.db-wal ar-demo.db-shm __pycache__ */__pycache__ bench/out/.selfcheck