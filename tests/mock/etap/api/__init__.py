"""Mock of the etapPy client (shape only) for offline tests."""
import json
class _App:
    def __init__(s, url): s.url = url
    def ping(s):
        """Ping ETAP."""
        return "pong from " + s.url
    def getprojectname(s): return "DATN_PV"
class _PD:
    def getxml(s):
        """Return one-line diagram XML."""
        return '<ETAP><Bus ID="B1" kV="0.4"/><Bus ID="B2" kV="0.4"/></ETAP>'
    def getbuses(s): return json.dumps([{"ID": "B1"}, {"ID": "B2"}])
    def createelement(s, elementType, name, x=0, y=0):
        """Create an element (mock)."""
        return {"created": elementType, "name": name, "x": x, "y": y}
class _ST:
    def runlf(s, config="Normal", studycase="LF"):
        return "LF done: %s/%s" % (config, studycase)
class _Conn:
    def __init__(s, url):
        s.application = _App(url); s.projectdata = _PD(); s.studies = _ST()
def connect(url):
    """Connect to an ETAP instance."""
    print("mock connect printing to stdout (must not break MCP)")
    return _Conn(url)
