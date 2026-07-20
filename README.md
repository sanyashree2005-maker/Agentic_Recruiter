# Agentic Recruitment System

A dynamic, production-grade 4-agent recruitment pipeline that processes any job description, compiles parameterized Snowflake SQL queries, and ranks candidates based on tiered profile evidence. 

While built to support **any custom job description** copy-pasted or uploaded by a recruiter, it comes with a pre-loaded **Flipkart Senior Staff DS (G13), Bengaluru** template as a reference demo.

---

## 🚀 Quickstart (Streamlit Web App)

```bash
# 1. Set up a virtual environment
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create environment configuration
cp .env.example .env          # Set GROQ_API_KEY, LLM_PROVIDER=groq, MOCK_LLM=0

# 4. Verify test suite compatibility
python run_tests.py

# 5. Launch the Streamlit dashboard
streamlit run app.py




