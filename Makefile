.PHONY: test demo crash report clean

PY ?= python

test:
	$(PY) -m unittest discover -s tests -t . -v

demo:
	$(PY) -m ar.cli demo -n 3

crash:
	$(PY) -m ar.cli crash

report:
	$(PY) -m ar.cli report

clean:
	rm -rf .ar_notes .testtmp ar-demo.db ar-demo.db-wal ar-demo.db-shm __pycache__ */__pycache__